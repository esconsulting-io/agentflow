import os
import mimetypes
from pathlib import Path as PathLib
from fastapi import HTTPException, Query  # type: ignore

from . import doc_router, logger


@doc_router.get("/document")
async def get_document_content(file_path: str = Query(..., description="Path to the document file")):
    try:
        if not file_path:
            raise HTTPException(status_code=400, detail="file_path parameter is required")

        file_path = os.path.normpath(file_path)
        if '..' in file_path or file_path.startswith('/'):
            raise HTTPException(status_code=400, detail="Invalid file path")

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Document not found: {file_path}")

        file_stat = os.stat(file_path)
        file_size = file_stat.st_size
        last_modified = file_stat.st_mtime
        mime_type, _ = mimetypes.guess_type(file_path)
        file_extension = PathLib(file_path).suffix.lower()

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
            encoding = 'utf-8'
        except UnicodeDecodeError:
            try:
                with open(file_path, 'r', encoding='latin-1') as f:
                    content = f.read()
                encoding = 'latin-1'
            except Exception:
                with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read()
                encoding = 'utf-8-ignore'

        file_type_map = {
            '.txt': 'text',
            '.md': 'markdown',
            '.pdf': 'pdf',
            '.doc': 'word',
            '.docx': 'word',
            '.html': 'html',
            '.json': 'json',
            '.csv': 'csv',
            '.xlsx': 'excel',
        }
        file_type = file_type_map.get(file_extension, 'document')

        return {
            "filename": os.path.basename(file_path),
            "file_path": file_path,
            "content": content,
            "size": file_size,
            "last_modified": last_modified,
            "file_type": file_type,
            "encoding": encoding,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching document '{file_path}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error reading document: {str(e)}")


