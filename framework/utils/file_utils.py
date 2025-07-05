"""
File utilities for knowledge base operations.

Extracted from KnowledgeBaseService to follow .cursorrules principle of 
simplicity over extensibility - removing unnecessary service layer abstraction.
"""

import os
import uuid
import mimetypes
from typing import List, Dict, Any, Optional
from pathlib import Path
from datetime import datetime, timezone

try:
    from fastapi import UploadFile, HTTPException  # type: ignore
except ImportError:
    # Graceful fallback for environments without FastAPI
    class UploadFile:
        def __init__(self, filename: str = "", content_type: str = ""):
            self.filename = filename
            self.content_type = content_type
        async def read(self) -> bytes:
            return b""
        async def seek(self, position: int) -> None:
            pass
    
    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: str):
            self.status_code = status_code
            self.detail = detail
            super().__init__(detail)

from framework.streaming.enhanced_logger import get_logger

logger = get_logger()

# File management configuration
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB per file
MAX_TOTAL_SIZE = 500 * 1024 * 1024  # 500MB total per KB
SUPPORTED_FILE_TYPES = {
    '.txt', '.md', '.pdf', '.docx', '.doc', 
    '.html', '.htm', '.rtf', '.csv', '.json'
}


async def get_file_metadata(file_path: str) -> Dict[str, Any]:
    """Get metadata for a specific file."""
    try:
        path = Path(file_path)
        if path.exists():
            stat = path.stat()
            
            result = {
                "filename": path.name,
                "filepath": str(path),
                "size_bytes": stat.st_size,
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "file_type": path.suffix.lstrip('.') or "unknown",
                "last_modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                "processing_status": "processed"
            }
            return result
        else:
            # File doesn't exist at the expected path
            result = {
                "filename": Path(file_path).name,
                "filepath": file_path,
                "size_bytes": 0,
                "size_mb": 0.0,
                "file_type": Path(file_path).suffix.lstrip('.') or "unknown",
                "last_modified": datetime.now(timezone.utc).isoformat(),
                "processing_status": "missing"
            }
            return result
    except Exception as e:
        logger.warning(f"Error getting metadata for file '{file_path}': {e}")
        return {
            "filename": Path(file_path).name,
            "filepath": file_path,
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": "unknown",
            "last_modified": datetime.now(timezone.utc).isoformat(),
            "processing_status": "error",
            "error": str(e)
        }


async def validate_uploaded_files(files: List[UploadFile]) -> None:
    """Comprehensive file validation with security checks."""
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")
    
    total_size = 0
    
    for file in files:
        # Validate individual file
        file_validation = await validate_single_file(file)
        total_size += file_validation["size"]
    
    # Check total size limit
    if total_size > MAX_TOTAL_SIZE:
        size_mb = total_size / (1024 * 1024)
        limit_mb = MAX_TOTAL_SIZE / (1024 * 1024)
        raise HTTPException(
            status_code=413,
            detail=f"Total file size ({size_mb:.1f}MB) exceeds limit ({limit_mb:.1f}MB)"
        )
    
    logger.info(f"Validated {len(files)} files, total size: {total_size / (1024 * 1024):.1f}MB")


async def validate_single_file(file: UploadFile) -> Dict[str, Any]:
    """Validate a single uploaded file."""
    # Check file size
    file_content = await file.read()
    file_size = len(file_content)
    await file.seek(0)  # Reset file pointer
    
    if file_size > MAX_FILE_SIZE:
        size_mb = file_size / (1024 * 1024)
        limit_mb = MAX_FILE_SIZE / (1024 * 1024)
        raise HTTPException(
            status_code=413,
            detail=f"File '{file.filename}' ({size_mb:.1f}MB) exceeds size limit ({limit_mb:.1f}MB)"
        )
    
    # Validate filename
    if not file.filename or file.filename.strip() == "":
        raise HTTPException(status_code=400, detail="File must have a valid filename")
    
    # Check for dangerous filenames
    dangerous_patterns = ['..', '/', '\\', ':', '*', '?', '"', '<', '>', '|']
    if any(pattern in file.filename for pattern in dangerous_patterns):
        raise HTTPException(
            status_code=400,
            detail=f"Filename '{file.filename}' contains invalid characters"
        )
    
    # Validate file extension
    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in SUPPORTED_FILE_TYPES:
        supported = ', '.join(sorted(SUPPORTED_FILE_TYPES))
        raise HTTPException(
            status_code=415,
            detail=f"File type '{file_ext}' not supported. Supported types: {supported}"
        )
    
    return {
        "filename": file.filename,
        "size": file_size,
        "type": file_ext,
        "mime_type": file.content_type,
        "validation_status": "passed"
    }


async def save_uploaded_file(file: UploadFile, kb_dir: Path) -> Path:
    """Save an uploaded file to the KB directory."""
    # Generate unique filename to avoid conflicts
    file_id = uuid.uuid4().hex[:8]
    filename = f"{file_id}_{file.filename}"
    file_path = kb_dir / filename
    
    # Save file
    content = await file.read()
    with open(file_path, "wb") as f:
        f.write(content)
    
    logger.debug(f"Saved uploaded file: {file_path}")
    return file_path


async def save_uploaded_files(files: List[UploadFile], kb_name: str) -> List[str]:
    """Save uploaded files and return their paths."""
    # Create directory for this KB
    upload_dir = Path("uploads/knowledge_bases")
    upload_dir.mkdir(parents=True, exist_ok=True)
    kb_dir = upload_dir / kb_name
    kb_dir.mkdir(parents=True, exist_ok=True)
    
    saved_files = []
    
    for file in files:
        file_path = await save_uploaded_file(file, kb_dir)
        saved_files.append(str(file_path))
    
    return saved_files


def determine_source_type(file_paths: List[str]) -> str:
    """Determine the appropriate source type based on file extensions."""
    extensions = [Path(path).suffix.lower() for path in file_paths]
    
    # Priority: PDF > DOCX > generic file
    if any(ext == '.pdf' for ext in extensions):
        return "pdf"
    elif any(ext in ['.docx', '.doc'] for ext in extensions):
        return "docx"
    else:
        return "file"


def cleanup_kb_data(kb_name: str) -> None:
    """Clean up all data associated with a knowledge base."""
    try:
        # Remove uploaded files directory
        upload_dir = Path("uploads/knowledge_bases")
        kb_dir = upload_dir / kb_name
        if kb_dir.exists():
            import shutil
            shutil.rmtree(kb_dir)
        
        logger.debug(f"Cleaned up data for KB '{kb_name}'")
        
    except Exception as e:
        logger.warning(f"Error cleaning up data for KB '{kb_name}': {e}") 