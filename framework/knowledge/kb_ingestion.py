"""
Knowledge Base ingestion module.

This module contains all document ingestion functionality for KnowledgeBase,
extracted for better organization and maintainability.

The KBIngestion class takes a reference to the parent KnowledgeBase and
provides all ingestion-related operations.
"""

import hashlib
import os
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from framework.database.connection import get_current_tenant
from framework.knowledge.base import Document as BaseDocument
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.services.s3_service import get_s3_service

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase

logger = get_logger()


class KBIngestion:
    """
    Handles all document ingestion operations for a KnowledgeBase.
    
    This class is instantiated by KnowledgeBase and provides methods for:
    - Building/loading the vector database from source files
    - Incremental file processing with change detection
    - Adding content from various sources (files, URLs, text, S3)
    - Upserting documents by content hash
    
    All methods reference the parent KB for shared resources like
    embedder, vector_db, and configuration.
    """
    
    def __init__(self, kb: "KnowledgeBase"):
        """Initialize with reference to parent KnowledgeBase."""
        self._kb = kb
    
    async def build_or_load(self) -> None:
        """
        Load the vector DB from cache if valid, otherwise build from source.
        """
        kb = self._kb
        
        if not kb.source_paths:
            kb._source = None
            kb._vector_db = kb._create_vector_db()
            return

        if await kb._is_cache_valid():
            await kb.vector_db.load("")
        else:
            docs_to_embed: list[BaseDocument] = []

            kb._source = kb._create_source()
            kb._vector_db = kb._create_vector_db()

            source_loader = kb.source.load()
            async for doc in source_loader:
                docs_to_embed.append(doc)

            if docs_to_embed:
                self._apply_global_chunk_numbering(docs_to_embed)
                final_docs = await self._apply_contextual_retrieval(docs_to_embed)

                contents = [doc.content.replace("\x00", "\ufffd") for doc in final_docs]
                
                await kb.embedder.initialize()
                embeddings = await kb.embedder.embed_documents(contents)
                title_embeddings = None
                additional_field_embeddings: dict[str, list[list[float]]] = {}
                
                if kb.multi_vector_fields:
                    titles = [d.metadata.get("title") or d.metadata.get("section_title") or "" for d in final_docs]
                    title_embeddings = await kb.embedder.embed_documents(titles)
                    
                    for field in kb.multi_vector_fields:
                        if field in ("title", "section_title"):
                            continue
                        values = [d.metadata.get(field, "") for d in final_docs]
                        field_embs = await kb.embedder.embed_documents(values)
                        additional_field_embeddings[field] = field_embs

                doc_groups = defaultdict(list)
                for i, doc in enumerate(final_docs):
                    src_file = (
                        doc.metadata.get("source_file")
                        or doc.metadata.get("filename")
                        or (doc.id.rsplit("_", 1)[0] if "_" in doc.id else "unknown")
                    )
                    doc_groups[src_file].append((i, doc))
                
                for source_file, doc_indices in doc_groups.items():
                    await self._process_document_group(
                        source_file, doc_indices, final_docs, embeddings,
                        title_embeddings, additional_field_embeddings
                    )
    
    async def _process_document_group(
        self,
        source_file: str,
        doc_indices: list,
        final_docs: list,
        embeddings: list,
        title_embeddings: list | None,
        additional_field_embeddings: dict,
    ) -> None:
        """Process a group of documents from the same source file."""
        import uuid as _uuid
        kb = self._kb
        
        doc_chunks = [doc for _, doc in doc_indices]
        doc_embeddings = [embeddings[i] for i, _ in doc_indices]
        doc_title_embeddings = None
        if title_embeddings is not None:
            doc_title_embeddings = [title_embeddings[i] for i, _ in doc_indices]
        
        doc_additional_field_embeddings: dict[str, list[list[float]]] | None = None
        if additional_field_embeddings:
            doc_additional_field_embeddings = {}
            for field, embs in additional_field_embeddings.items():
                doc_additional_field_embeddings[field] = [embs[i] for i, _ in doc_indices]
        
        file_hash = None
        for path in kb.source_paths:
            if os.path.basename(path) == os.path.basename(source_file) or path == source_file:
                try:
                    with open(path, "rb") as f:
                        file_hash = hashlib.sha256(f.read()).hexdigest()
                    break
                except Exception:
                    pass
        
        if not file_hash:
            content = "".join(chunk.content for chunk in doc_chunks)
            file_hash = hashlib.sha256(content.encode()).hexdigest()
        
        effective_source_file = (
            doc_chunks[0].metadata.get("source_file") if doc_chunks else source_file
        )
        
        canonical_key = f"{kb.id}/{effective_source_file}"
        document_uuid = _uuid.uuid5(_uuid.NAMESPACE_URL, canonical_key).hex
        
        filename = os.path.basename(effective_source_file)
        document_id = os.path.splitext(filename)[0]
        
        # Handle URLs with empty basenames (like homepages)
        if not document_id and effective_source_file:
            document_id = hashlib.md5(effective_source_file.encode()).hexdigest()[:16]
            logger.warning(f"Generated fallback document_id for: {effective_source_file}")
        
        s3_key = f"knowledge_bases/{kb.id}/{effective_source_file}"
        
        for _idx, _chunk in enumerate(doc_chunks):
            canonical_id = f"{kb.id}:{document_uuid}:{_idx}"
            _chunk.id = canonical_id
            
            if hasattr(_chunk, "metadata"):
                if hasattr(_chunk.metadata, "chunk_index"):
                    _chunk.metadata.chunk_index = _idx
                if hasattr(_chunk.metadata, "document_uuid"):
                    _chunk.metadata.document_uuid = document_uuid
                if hasattr(_chunk.metadata, "source_file"):
                    _chunk.metadata.source_file = effective_source_file
                if isinstance(_chunk.metadata, dict):
                    _chunk.metadata["chunk_index"] = _idx
                    _chunk.metadata["document_uuid"] = document_uuid
                    _chunk.metadata["source_file"] = effective_source_file
        
        await kb.vector_db.add_document_chunks(
            document_id=document_id,
            chunks=doc_chunks,
            embeddings=doc_embeddings,
            file_hash=file_hash,
            s3_key=s3_key,
            source_file=effective_source_file,
            title_embeddings=doc_title_embeddings,
            additional_field_embeddings=doc_additional_field_embeddings,
        )
    
    async def append_files(self, new_paths: list[str]) -> None:
        """Append new files to the knowledge base."""
        kb = self._kb
        if not new_paths:
            return
        kb.source_paths.extend([p for p in new_paths if p not in kb.source_paths])
        kb._source = kb._create_source()
        await self.build_or_load()

    async def replace_files(self, replacement_paths: list[str]) -> None:
        """Replace all files in the knowledge base."""
        kb = self._kb
        kb.source_paths = list(replacement_paths or [])
        kb._source = kb._create_source()
        await self.build_or_load()

    async def remove_files(self, remove_paths: list[str]) -> None:
        """Remove files from the knowledge base."""
        kb = self._kb
        if not remove_paths:
            return
        remove_set = set(remove_paths)
        kb.source_paths = [p for p in kb.source_paths if p not in remove_set]
        kb._source = kb._create_source() if kb.source_paths else None
        await self.build_or_load()
    
    async def process_file_incrementally(
        self, 
        s3_key: str, 
        force_reprocess: bool = False,
        skip_if_exists: bool = False,
    ) -> dict[str, Any]:
        """Process a single file incrementally with change detection."""
        kb = self._kb
        
        tenant = get_current_tenant()
        if not tenant:
            return {"status": "error", "message": "Tenant context not available for S3 access"}
        s3_service = get_s3_service(tenant)
        
        document_id = Path(s3_key).stem
        local_path = await s3_service.download_kb_file(s3_key)
        
        try:
            with open(local_path, "rb") as f:
                file_hash = hashlib.sha256(f.read()).hexdigest()
            
            await s3_service.get_kb_file_metadata(s3_key)
            
            if not force_reprocess:
                existing_info = await kb.vector_db.get_document_info(document_id)
                
                should_skip = False
                reason = ""
                if skip_if_exists and existing_info:
                    should_skip = True
                    reason = "document exists"
                elif existing_info and existing_info.get("file_hash") == file_hash:
                    should_skip = True
                    reason = "file unchanged (hash match)"
                
                if should_skip:
                    os.remove(local_path)
                    return {
                        "status": "skipped",
                        "document_id": document_id,
                        "file_hash": file_hash,
                        "chunk_count": existing_info.get("chunk_count") if existing_info else 0,
                        "reason": reason,
                    }
            
            from framework.knowledge.sources.file import FileKnowledgeSource
            
            chunk_cfg = kb._create_chunking_config()
            source = FileKnowledgeSource(
                paths=[local_path],
                chunking_config=chunk_cfg,
                enrichment_schema=kb.enrichment_schema,
                kb_metadata=kb.kb_metadata,
            )
            
            chunks = []
            async for doc in source.load():
                chunks.append(doc)
            
            if not chunks:
                os.remove(local_path)
                return {"status": "error", "message": "No chunks extracted from file"}
            
            for chunk in chunks:
                if hasattr(chunk.metadata, "source_file"):
                    chunk.metadata.source_file = s3_key
                elif isinstance(chunk.metadata, dict):
                    chunk.metadata["source_file"] = s3_key
            
            chunks = await self._apply_contextual_retrieval(chunks)
            
            await kb.embedder.initialize()
            contents = [chunk.content for chunk in chunks]
            embeddings = await kb.embedder.embed_documents(contents)
            
            existing = await kb.vector_db.document_exists(document_id)
            if existing:
                await kb.vector_db.delete_document_chunks(document_id)
                status = "updated"
            else:
                status = "added"
            
            source_file = chunks[0].metadata.get("source_file", Path(s3_key).name) if chunks else Path(s3_key).name
            
            await kb.vector_db.add_document_chunks(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                s3_key=s3_key,
                source_file=source_file
            )
            
            os.remove(local_path)
            
            return {
                "status": status,
                "document_id": document_id,
                "file_hash": file_hash,
                "chunk_count": len(chunks),
                "s3_key": s3_key
            }
        finally:
            if os.path.exists(local_path):
                os.remove(local_path)
    
    async def refresh_from_s3(self) -> dict[str, Any]:
        """Refresh KB by processing all files from S3 incrementally."""
        kb = self._kb
        
        if not kb._db_backed or not kb._s3_prefix:
            return {"status": "error", "message": "KB is not database-backed"}
        
        tenant = get_current_tenant()
        if not tenant:
            return {"status": "error", "message": "Tenant context not available for S3 access"}
        s3_service = get_s3_service(tenant)
        
        files = await s3_service.list_kb_files(kb._id)
        
        results = {
            "added": 0,
            "updated": 0,
            "skipped": 0,
            "errors": 0,
            "total_chunks": 0,
        }
        
        for file_meta in files:
            s3_key = file_meta["key"]
            result = await self.process_file_incrementally(s3_key)
            
            status = result.get("status")
            if status in results:
                results[status] += 1
            
            if result.get("chunk_count"):
                results["total_chunks"] += result["chunk_count"]
        
        return results
    
    async def add_content(
        self,
        path: str | None = None,
        url: str | None = None,
        text: str | None = None,
        s3_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        skip_if_exists: bool = True,
        force_reprocess: bool = False,
    ) -> dict[str, Any]:
        """Add content to knowledge base from various sources."""
        kb = self._kb
        
        provided = sum(1 for x in [path, url, text, s3_key] if x is not None)
        if provided != 1:
            return {"status": "error", "message": "Provide exactly one of: path, url, text, or s3_key"}
        
        if not kb._initialized:
            await kb.initialize()
        
        if s3_key:
            return await self.process_file_incrementally(
                s3_key=s3_key,
                force_reprocess=force_reprocess
            )
        
        elif path:
            return await self._add_content_from_path(path, metadata, skip_if_exists, force_reprocess)
        
        elif url:
            return {"status": "error", "message": "URL support not yet implemented. Use create-from-files endpoint."}
        
        elif text:
            return await self._add_content_from_text(text, metadata, skip_if_exists, force_reprocess)
        
        return {"status": "error", "message": "No content source provided"}
    
    async def _add_content_from_path(
        self,
        path: str,
        metadata: dict[str, Any] | None,
        skip_if_exists: bool,
        force_reprocess: bool,
    ) -> dict[str, Any]:
        """Add content from a file path."""
        kb = self._kb
        
        file_path = Path(path)
        if not file_path.exists():
            return {"status": "error", "message": f"File not found: {path}"}
        
        with open(file_path, "rb") as f:
            file_hash = hashlib.sha256(f.read()).hexdigest()
        
        document_id = file_path.stem
        if skip_if_exists and not force_reprocess:
            existing = await kb.vector_db.get_document_info(document_id)
            if existing and existing.get("file_hash") == file_hash:
                return {
                    "status": "skipped",
                    "message": "Content already exists (hash match)",
                    "document_id": document_id,
                    "file_hash": file_hash,
                }
        
        from framework.knowledge.sources.file import FileKnowledgeSource
        
        chunk_cfg = kb._create_chunking_config()
        source = FileKnowledgeSource(
            paths=[str(file_path)],
            chunking_config=chunk_cfg,
            enrichment_schema=kb.enrichment_schema,
            kb_metadata=metadata or {},
        )
        
        chunks = []
        async for doc in source.load():
            chunks.append(doc)
        
        if not chunks:
            return {"status": "error", "message": "No chunks extracted from file"}
        
        await kb.embedder.initialize()
        contents = [chunk.content for chunk in chunks]
        embeddings = await kb.embedder.embed_documents(contents)
        
        await kb.vector_db.add_document_chunks(
            document_id=document_id,
            chunks=chunks,
            embeddings=embeddings,
            file_hash=file_hash,
            s3_key=f"knowledge_bases/{kb.id}/{file_path.name}",
            source_file=file_path.name,
        )
        
        return {
            "status": "added",
            "document_id": document_id,
            "chunk_count": len(chunks),
            "file_hash": file_hash,
        }
    
    async def _add_content_from_text(
        self,
        text: str,
        metadata: dict[str, Any] | None,
        skip_if_exists: bool,
        force_reprocess: bool,
    ) -> dict[str, Any]:
        """Add content from raw text."""
        kb = self._kb
        
        text_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
        document_id = f"text_{text_hash}"
        
        if skip_if_exists and not force_reprocess:
            existing = await kb.vector_db.document_exists(document_id)
            if existing:
                return {
                    "status": "skipped",
                    "message": "Text content already exists",
                    "document_id": document_id,
                }
        
        from framework.knowledge.chunking import DocumentSplitter
        
        chunk_cfg = kb._create_chunking_config()
        chunker = DocumentSplitter.create_chunker(chunk_cfg)
        
        chunk_metadata = metadata or {}
        chunk_metadata["source_file"] = f"text_{text_hash}.txt"
        chunk_metadata["document_type"] = "text"
        
        chunks = await chunker.chunk_text_with_metadata(
            text=text,
            source_path=f"text_{text_hash}.txt",
            metadata=chunk_metadata
        )
        
        if not chunks:
            return {"status": "error", "message": "No chunks extracted from text"}
        
        await kb.embedder.initialize()
        contents = [chunk.content for chunk in chunks]
        embeddings = await kb.embedder.embed_documents(contents)
        
        file_hash = hashlib.sha256(text.encode()).hexdigest()
        await kb.vector_db.add_document_chunks(
            document_id=document_id,
            chunks=chunks,
            embeddings=embeddings,
            file_hash=file_hash,
            s3_key=f"knowledge_bases/{kb.id}/text_{text_hash}.txt",
            source_file=f"text_{text_hash}.txt",
        )
        
        return {
            "status": "added",
            "document_id": document_id,
            "chunk_count": len(chunks),
            "file_hash": file_hash,
        }
    
    async def upsert(
        self,
        content_hash: str,
        documents: list[BaseDocument],
        metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Upsert documents by content hash."""
        kb = self._kb
        
        if not documents:
            return {"status": "error", "message": "No documents provided"}
        
        if not kb._initialized:
            await kb.initialize()
        
        document_id = content_hash
        
        if metadata:
            for doc in documents:
                if isinstance(doc.metadata, dict):
                    doc.metadata.update(metadata)
        
        await kb.embedder.initialize()
        contents = [doc.content for doc in documents]
        embeddings = await kb.embedder.embed_documents(contents)
        
        content_str = "".join(contents)
        file_hash = hashlib.sha256(content_str.encode()).hexdigest()
        
        existing = await kb.vector_db.document_exists(document_id)
        
        if existing:
            await kb.vector_db.delete_document_chunks(document_id)
        
        await kb.vector_db.add_document_chunks(
            document_id=document_id,
            chunks=documents,
            embeddings=embeddings,
            file_hash=file_hash,
            s3_key=f"knowledge_bases/{kb.id}/{content_hash}",
            source_file=content_hash,
        )
        
        return {
            "status": "updated" if existing else "added",
            "document_id": document_id,
            "chunk_count": len(documents),
            "file_hash": file_hash,
        }
    
    async def _apply_enrichment(self, documents: list[BaseDocument]) -> list[BaseDocument]:
        """Apply LLM enrichment to documents (runs before embedding)."""
        kb = self._kb
        
        if not kb.enrichment_schema:
            return documents
        
        enrichment_service = ServiceRegistry.get("enrichment_service")
        
        items = [
            (doc.content, {"chunk_id": doc.id, "source_file": doc.metadata.get("source_file")})
            for doc in documents
        ]
        
        results = await enrichment_service.enrich_batch(
            items=items,
            schema=kb.enrichment_schema,
        )
        
        for doc, result in zip(documents, results):
            if result.get("success"):
                enriched_metadata = result.get("metadata", {})
                
                if hasattr(doc.metadata, "update"):
                    doc.metadata.update(enriched_metadata)
                elif isinstance(doc.metadata, dict):
                    doc.metadata.update(enriched_metadata)
        
        return documents

    async def _apply_contextual_retrieval(self, documents: list[BaseDocument]) -> list[BaseDocument]:
        """Apply contextual retrieval if enabled (Anthropic technique)."""
        kb = self._kb
        
        if not kb.contextual_processor:
            return documents

        doc_groups: dict[str, dict] = {}
        for doc in documents:
            source_file = doc.metadata.get("source_file", "unknown")
            if source_file not in doc_groups:
                doc_groups[source_file] = {"chunks": [], "content": ""}
            doc_groups[source_file]["chunks"].append(doc)

            original_content = doc.metadata.get("original_document_content")
            if original_content and not doc_groups[source_file]["content"]:
                doc_groups[source_file]["content"] = original_content

        processed_docs: list[BaseDocument] = []

        for source_file, group_data in doc_groups.items():
            chunks = group_data["chunks"]
            document_content = group_data["content"]

            if not document_content:
                sorted_chunks = sorted(chunks, key=lambda x: x.metadata.get("chunk_number", 0))
                document_content = "\n\n".join([chunk.content for chunk in sorted_chunks])

            if not document_content:
                processed_docs.extend(chunks)
                continue
            
            mode = kb.contextual_mode.lower()
            if mode == "prepend":
                processed_chunks = await kb.contextual_processor.process_document(
                    document_content=document_content,
                    chunks=chunks,
                    document_id=source_file,
                )
                processed_docs.extend(processed_chunks)
            elif mode == "field":
                processed_chunks = await kb.contextual_processor.process_document(
                    document_content=document_content,
                    chunks=chunks,
                    document_id=source_file,
                )
                ctx_by_id: dict[str, str] = {}
                for pc in processed_chunks:
                    ctx = (pc.metadata or {}).get("context", "")
                    if ctx and isinstance(ctx, str):
                        ctx = ctx.strip()
                        if len(ctx) > kb.context_max_chars:
                            ctx = ctx[: kb.context_max_chars].rstrip()
                    ctx_by_id[pc.id] = ctx
                
                for c in chunks:
                    ctx = ctx_by_id.get(c.id, "")
                    if hasattr(c.metadata, "update"):
                        c.metadata.update({"context": ctx})
                    elif isinstance(c.metadata, dict):
                        c.metadata["context"] = ctx
                
                processed_docs.extend(chunks)
            elif mode == "overview":
                processed_docs.extend(chunks)
                overview_content, overview_ctx = await kb.contextual_processor.process_single_chunk(
                    document_content=document_content,
                    chunk_content="",
                    chunk_metadata={"source_file": source_file},
                )
                overview_text = (overview_ctx or overview_content or "").strip()
                if len(overview_text) > kb.context_max_chars:
                    overview_text = overview_text[: kb.context_max_chars].rstrip()
                from framework.knowledge.base import Document as _Doc

                overview_doc = _Doc(
                    id=f"{source_file}__overview",
                    content=overview_text,
                    metadata={
                        "is_overview": True,
                        "source_file": source_file,
                        "section_title": "Overview",
                    },
                )
                processed_docs.append(overview_doc)
            else:
                processed_docs.extend(chunks)
        
        return processed_docs

    def _apply_global_chunk_numbering(self, documents: list[BaseDocument]) -> None:
        """Apply global chunk numbering across all documents."""
        doc_groups: dict[str, list[BaseDocument]] = {}
        for doc in documents:
            source_file = doc.metadata.get("source_file", "unknown")
            if source_file not in doc_groups:
                doc_groups[source_file] = []
            doc_groups[source_file].append(doc)

        global_chunk_index = 0
        total_chunks = len(documents)

        for source_file in sorted(doc_groups.keys()):
            doc_list = doc_groups[source_file]
            doc_list.sort(key=lambda d: d.metadata.get("chunk_index", 0))

            for doc in doc_list:
                doc.chunk_index = global_chunk_index

                if hasattr(doc.metadata, "custom"):
                    doc.metadata.custom["chunk_index"] = global_chunk_index
                    doc.metadata.custom["kb_chunk_index"] = global_chunk_index
                    doc.metadata.custom["total_kb_chunks"] = total_chunks

                    if "source" in doc.metadata.custom:
                        doc.metadata.source = doc.metadata.custom["source"]

                elif isinstance(doc.metadata, dict):
                    doc.metadata["chunk_index"] = global_chunk_index
                    doc.metadata["kb_chunk_index"] = global_chunk_index
                    doc.metadata["total_kb_chunks"] = total_chunks

                global_chunk_index += 1
