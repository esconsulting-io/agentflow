import mimetypes
import os
from pathlib import Path as PathLib

from fastapi import File, HTTPException, Query, UploadFile  # type: ignore

from app.endpoints.knowledge_bases import doc_router, logger


@doc_router.get("/document")
async def get_document_content(file_path: str = Query(..., description="Path to the document file")):
    try:
        if not file_path:
            raise HTTPException(status_code=400, detail="file_path parameter is required")

        file_path = os.path.normpath(file_path)
        
        # Security check: only block path traversal attacks
        if ".." in file_path:
            raise HTTPException(status_code=400, detail="Path traversal not allowed")

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Document not found: {file_path}")

        file_stat = os.stat(file_path)
        file_size = file_stat.st_size
        last_modified = file_stat.st_mtime
        mime_type, _ = mimetypes.guess_type(file_path)
        file_extension = PathLib(file_path).suffix.lower()

        # Handle different file types appropriately
        if file_extension == ".docx":
            try:
                # Use docx parsing for Word documents
                from docx import Document as DocxDocument
                doc = DocxDocument(file_path)
                paragraphs = []
                for para in doc.paragraphs:
                    if para.text.strip():
                        paragraphs.append(para.text)
                content = "\n\n".join(paragraphs)
                encoding = "docx-parsed"
            except Exception as e:
                logger.error(f"Failed to parse DOCX file {file_path}: {e}")
                raise HTTPException(status_code=400, detail=f"Could not parse DOCX file: {str(e)}")
        elif file_extension in [".pdf"]:
            raise HTTPException(status_code=400, detail=f"PDF viewing not supported in this endpoint. File: {os.path.basename(file_path)}")
        else:
            # Handle text files
            try:
                with open(file_path, encoding="utf-8") as f:
                    content = f.read()
                encoding = "utf-8"
            except UnicodeDecodeError:
                try:
                    with open(file_path, encoding="latin-1") as f:
                        content = f.read()
                    encoding = "latin-1"
                except Exception:
                    with open(file_path, encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                    encoding = "utf-8-ignore"

        file_type_map = {
            ".txt": "text",
            ".md": "markdown",
            ".pdf": "pdf",
            ".doc": "word",
            ".docx": "word",
            ".html": "html",
            ".json": "json",
            ".csv": "csv",
            ".xlsx": "excel",
        }
        file_type = file_type_map.get(file_extension, "document")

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
        raise HTTPException(status_code=500, detail=f"Error reading document: {str(e)}") from e


@doc_router.post("/document/preview")
async def preview_document_from_upload(file: UploadFile = File(...)):
    try:
        if not file or not getattr(file, "filename", None):
            raise HTTPException(status_code=400, detail="File is required")

        filename = file.filename
        from pathlib import Path as PathLib

        ext = PathLib(filename).suffix.lower()

        content = ""
        encoding = "utf-8"
        file_type_map = {
            ".txt": "text",
            ".md": "markdown",
            ".markdown": "markdown",
            ".json": "json",
            ".csv": "csv",
            ".html": "html",
            ".htm": "html",
            ".docx": "word",
            ".pdf": "pdf",
            ".rtf": "text",
            ".xlsx": "excel",
            ".xls": "excel",
        }
        file_type = file_type_map.get(ext, "document")

        # Handle common text-like files directly
        if ext in (".txt", ".md", ".markdown", ".json", ".csv", ".html", ".htm"):
            data = await file.read()
            try:
                content = data.decode("utf-8")
                encoding = "utf-8"
            except Exception:
                try:
                    content = data.decode("latin-1")
                    encoding = "latin-1"
                except Exception:
                    content = data.decode("utf-8", errors="ignore")
                    encoding = "utf-8-ignore"
        elif ext == ".docx":
            try:
                import docx  # type: ignore
            except Exception as e:
                raise HTTPException(status_code=500, detail="DOCX support not available on server") from e
            try:
                await file.seek(0)
                doc = docx.Document(file.file)  # type: ignore
                paragraphs = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
                content = "\n\n".join(paragraphs)
                encoding = "utf-8"
            except Exception as e:
                logger.warning(f"Failed to parse DOCX preview '{filename}': {e}")
                raise HTTPException(status_code=500, detail="Failed to parse DOCX content for preview")
        elif ext == ".pdf":
            # Prefer enhanced parser if available; fallback to PyMuPDF text
            try:
                import tempfile

                import fitz  # type: ignore

                await file.seek(0)
                data = await file.read()
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                    tmp.write(data)
                    tmp_path = tmp.name
                try:
                    doc = fitz.open(tmp_path)
                    pages = []
                    for i in range(len(doc)):
                        page = doc.load_page(i)
                        pages.append(page.get_text())
                    doc.close()
                    content = "\n\n".join([p for p in pages if p and p.strip()])
                    encoding = "utf-8"
                finally:
                    try:
                        import os as _os

                        _os.remove(tmp_path)
                    except Exception:
                        pass
            except Exception as e:
                logger.warning(f"PDF preview extraction failed for '{filename}': {e}")
                raise HTTPException(status_code=500, detail="Failed to extract PDF text for preview")
        elif ext == ".rtf":
            # Naive RTF to text stripping for preview
            data = await file.read()
            try:
                raw = data.decode("latin-1", errors="ignore")
                import re as _re

                # Remove RTF control words and groups
                txt = _re.sub(r"\\[A-Za-z]+-?\d* ?", "", raw)
                txt = _re.sub(r"{\\.*?}", "", txt)
                txt = _re.sub(r"[{}]", "", txt)
                content = txt
                encoding = "latin-1"
            except Exception as e:
                logger.warning(f"RTF preview extraction failed for '{filename}': {e}")
                raise HTTPException(status_code=500, detail="Failed to extract RTF text for preview")
        elif ext in (".xlsx", ".xls"):
            # Try to extract as CSV-like text
            try:
                await file.seek(0)
                if ext == ".xlsx":
                    try:
                        from openpyxl import load_workbook  # type: ignore
                    except Exception:
                        raise HTTPException(
                            status_code=500,
                            detail="XLSX support not available on server",
                        )
                    wb = load_workbook(filename=file.file, data_only=True)
                    ws = wb.active
                    rows = []
                    for row in ws.iter_rows(values_only=True):
                        vals = [(str(c) if c is not None else "") for c in row]
                        rows.append(",".join(vals))
                    content = "\n".join(rows)
                    encoding = "utf-8"
                else:
                    # .xls support requires xlrd; if unavailable, return error
                    try:
                        import xlrd  # type: ignore
                    except Exception:
                        raise HTTPException(
                            status_code=500,
                            detail="XLS support not available on server",
                        )
                    await file.seek(0)
                    data = await file.read()
                    book = xlrd.open_workbook(file_contents=data)
                    sheet = book.sheet_by_index(0)
                    rows = []
                    for r in range(sheet.nrows):
                        vals = [
                            (str(sheet.cell_value(r, c)) if sheet.cell_value(r, c) is not None else "")
                            for c in range(sheet.ncols)
                        ]
                        rows.append(",".join(vals))
                    content = "\n".join(rows)
                    encoding = "utf-8"
            except HTTPException:
                raise
            except Exception as e:
                logger.warning(f"Spreadsheet preview extraction failed for '{filename}': {e}")
                raise HTTPException(
                    status_code=500,
                    detail="Failed to extract spreadsheet text for preview",
                )
        else:
            # Try Vision-based OCR for images
            try:
                ctype = (getattr(file, "content_type", None) or "").lower()
                if ctype.startswith("image/"):
                    from framework.vision.analyzer import VisionAnalyzer

                    await file.seek(0)
                    img_bytes = await file.read()
                    analyzer = VisionAnalyzer()
                    prompt = "Extract and return the visible text content from this image in reading order."
                    ocr_text = await analyzer.analyze_image_from_bytes(
                        image_bytes=img_bytes,
                        prompt=prompt,
                        mime_type=ctype,
                        detail_level="high",
                    )
                    content = ocr_text or ""
                    encoding = "utf-8"
                else:
                    raise HTTPException(
                        status_code=415,
                        detail=f"Unsupported file type for preview: {ext}",
                    )
            except HTTPException:
                raise
            except Exception as e:
                logger.warning(f"Image OCR preview failed for '{filename}': {e}")
                raise HTTPException(status_code=500, detail="Failed to OCR image for preview")

        size_bytes = len(content.encode(encoding, errors="ignore")) if content else 0

        return {
            "filename": filename,
            "file_path": filename,
            "content": content,
            "size": size_bytes,
            "last_modified": 0,
            "file_type": file_type,
            "encoding": encoding,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating document preview: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error generating document preview: {str(e)}")
