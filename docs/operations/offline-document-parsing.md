# Offline built-in document extraction

Core's reachable built-in attachment and KB format readers use the bounded
native worker: Office documents, PDF text/preflight/rendering, images, text,
JSON, HTML, CSV, website content/metadata, source ZIP expansion, slide archives
and JSON/HTML-aware chunking. DOCX, XLSX and PPTX admission checks the package
directory before opening its content, including the independent metadata path.
Timeout/cancellation kills and reaps the process before releasing temporary
files and parser capacity. See [parser limits](../deployment.md#native-document-parser-limits).

Core full XLSX ingestion and attachment reads explicitly request every row;
the standalone reader's optional row limit does not bypass resource limits.
Public synchronous helpers retain their existing standalone contract. Their
current built-in runtime callers use the bounded async entrypoints. Installed
extensions must use those entrypoints or provide their own equivalent boundary.
Plain-text segmentation, semantic models, provider calls and accounted
transcription remain separate execution stages; this is not a general process,
filesystem or network sandbox for arbitrary extension code.

## Provision the existing tokenizer asset

Token-sized chunks use the existing fixed `cl100k_base` tokenizer. Its encoding
asset is an operator/image input, not a customer document or credential. During
a network-enabled build step, with the normal installed runtime dependencies:

```bash
export TIKTOKEN_CACHE_DIR=/opt/agentflow-tokenizer-cache
python -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'
sha256sum "$TIKTOKEN_CACHE_DIR/9b5ad71b2ce5302211f9c61530b329a4922fc6a4"
```

The current encoding asset's SHA256 must be:

```text
223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7
```

The pinned SDK constructor also verifies that checksum when loading the asset.
The current cache filename above comes from that SDK's encoding URL; requalify
the asset/cache contract when changing tokenizer dependencies.

Persist this directory in the runtime image or mount it read-only. Set
`TIKTOKEN_CACHE_DIR` to that same readable location for API and worker processes;
the parser's separate temporary directory still needs normal write access.
Only the resolved cache path is passed to the parser, with this precedence:
`TIKTOKEN_CACHE_DIR`, `DATA_GYM_CACHE_DIR`, then the host Python temporary
directory's `data-gym-cache`. Provider credentials and unrelated SDK settings
are not forwarded. An explicitly empty cache path retains SDK no-cache behavior
and cannot provide offline asset reuse.

No runtime download or asset installation was added. Missing assets can still
make the SDK attempt its existing download, so provision and verify the cache
before disabling network access or accepting ingestion traffic.

## Installed offline check

Run this from outside a source checkout in the installed deployment with
network access disabled and the cache supplied. It uses no database, embedding,
LLM or customer data:

```bash
python - <<'PY'
import asyncio
from framework.knowledge.chunking import ChunkingConfig, ChunkingStrategy, DocumentSplitter, LengthFunction

chunker = DocumentSplitter.create_chunker(ChunkingConfig(
    strategy=ChunkingStrategy.JSON,
    length_function=LengthFunction.TOKEN,
    chunk_size=200,
))
chunks = asyncio.run(chunker.chunk_text_with_metadata('{"status":"ready"}'))
assert len(chunks) == 1 and '"ready"' in chunks[0].content
print("Installed offline structural extraction passed")
PY
```

Local qualification installed an unpublished wheel into a clean target on the
available dependency image, without mounting a checkout. With network disabled
and the checksum-verified cache read-only, JSON/HTML structural chunking passed
under measured CPU 60 seconds, Linux address space 1 GiB and file size 64 MiB.
Ordinary DOCX tables and an XLSX tail beyond 1,000 rows were preserved, while
lowered ordinary-file package budgets rejected DOCX/XLSX and PPTX metadata.
DOCX paragraphs with no default paragraph style or an unnamed style remain ordinary
text. The native ingestion regression covers both archive forms through full-text
and preview extraction, retaining table evidence and one native parse per upload.
This proves the local installed path, not hosted image adoption or operator
cache provisioning in any installation. It performs no deployment.
