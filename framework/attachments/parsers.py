"""
Modular file parsers for different attachment types.

Each parser converts a file into structured text content that can be
injected into LLM context. Parsers follow a common protocol for consistency.
"""

import os
import json
from typing import Dict, Any, Protocol
from pathlib import Path

from framework.models.enums import FileType
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Configuration constants
MAX_PREVIEW_ROWS = 10  # For CSV/Excel preview
MAX_TEXT_LENGTH = 100_000  # Max characters per file


class FileParser(Protocol):
    """Protocol for file parsers."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        """
        Parse file and return structured content.
        
        Returns:
            Dict with keys:
            - text: String content for LLM context
            - structured: Optional structured data
            - summary: Brief description of file content
        """
        ...


class TextParser:
    """Parser for plain text files."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
            
            # Truncate if too long
            if len(content) > MAX_TEXT_LENGTH:
                content = content[:MAX_TEXT_LENGTH] + "\n[... content truncated ...]"
            
            word_count = len(content.split())
            
            return {
                "text": content,
                "structured": None,
                "summary": f"Text file with {word_count:,} words"
            }
        except Exception as e:
            logger.error(f"Error parsing text file {file_path}: {e}")
            return {
                "text": f"Error reading text file: {str(e)}",
                "structured": None,
                "summary": "Error reading text file"
            }


class PDFParser:
    """Parser for PDF files."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            # Try importing PyMuPDF, fall back to basic parsing
            try:
                import fitz  # PyMuPDF
                doc = fitz.open(file_path)
                text_content = []
                
                for page_num in range(doc.page_count):
                    page = doc.load_page(page_num)
                    text_content.append(page.get_text())
                
                doc.close()
                text = "\n".join(text_content)
                page_count = doc.page_count
                
            except ImportError:
                # Fallback: basic file info
                logger.warning("PyMuPDF not available. PDF parsing limited to metadata.")
                text = f"PDF file: {os.path.basename(file_path)}\n[PDF text extraction requires PyMuPDF]"
                page_count = "unknown"
            
            # Truncate if too long
            if len(text) > MAX_TEXT_LENGTH:
                text = text[:MAX_TEXT_LENGTH] + "\n[... content truncated ...]"
            
            word_count = len(text.split())
            
            return {
                "text": text,
                "structured": {"page_count": page_count},
                "summary": f"PDF with {page_count} pages, {word_count:,} words extracted"
            }
            
        except Exception as e:
            logger.error(f"Error parsing PDF file {file_path}: {e}")
            return {
                "text": f"Error reading PDF file: {str(e)}",
                "structured": None,
                "summary": "Error reading PDF file"
            }


class CSVParser:
    """Parser for CSV files."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            import pandas as pd
            
            # Read CSV with error handling
            try:
                df = pd.read_csv(file_path)
            except UnicodeDecodeError:
                # Try different encodings
                for encoding in ['latin-1', 'cp1252', 'iso-8859-1']:
                    try:
                        df = pd.read_csv(file_path, encoding=encoding)
                        break
                    except:
                        continue
                else:
                    raise ValueError("Could not decode CSV file")
            
            # Generate schema info
            schema = {col: str(dtype) for col, dtype in df.dtypes.items()}
            
            # Create preview (first N rows as markdown table)
            preview_df = df.head(MAX_PREVIEW_ROWS)
            markdown_table = preview_df.to_markdown(index=False, tablefmt="grid")
            
            # Build text content
            text_parts = [
                f"CSV File: {os.path.basename(file_path)}",
                f"Rows: {len(df):,}, Columns: {len(df.columns)}",
                f"Columns: {', '.join(df.columns.tolist())}",
                "",
                "Schema:",
                *[f"- {col}: {dtype}" for col, dtype in schema.items()],
                "",
                f"Preview (first {len(preview_df)} rows):",
                markdown_table
            ]
            
            if len(df) > MAX_PREVIEW_ROWS:
                text_parts.append(f"\n[... {len(df) - MAX_PREVIEW_ROWS:,} more rows not shown ...]")
            
            text = "\n".join(text_parts)
            
            return {
                "text": text,
                "structured": {
                    "schema": schema,
                    "row_count": len(df),
                    "column_count": len(df.columns),
                    "columns": df.columns.tolist()
                },
                "summary": f"CSV with {len(df):,} rows, {len(df.columns)} columns: {', '.join(df.columns.tolist()[:5])}{'...' if len(df.columns) > 5 else ''}"
            }
            
        except Exception as e:
            logger.error(f"Error parsing CSV file {file_path}: {e}")
            return {
                "text": f"Error reading CSV file: {str(e)}",
                "structured": None,
                "summary": "Error reading CSV file"
            }


class JSONParser:
    """Parser for JSON files."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            
            # Format JSON with indentation
            formatted_json = json.dumps(data, indent=2, ensure_ascii=False)
            
            # Truncate if too long
            if len(formatted_json) > MAX_TEXT_LENGTH:
                formatted_json = formatted_json[:MAX_TEXT_LENGTH] + "\n[... content truncated ...]"
            
            # Analyze structure
            if isinstance(data, dict):
                structure_info = f"Object with {len(data)} keys: {', '.join(list(data.keys())[:5])}{'...' if len(data) > 5 else ''}"
            elif isinstance(data, list):
                structure_info = f"Array with {len(data)} items"
            else:
                structure_info = f"Simple value: {type(data).__name__}"
            
            text = f"JSON File: {os.path.basename(file_path)}\nStructure: {structure_info}\n\nContent:\n{formatted_json}"
            
            return {
                "text": text,
                "structured": {"data": data, "type": type(data).__name__},
                "summary": f"JSON file - {structure_info}"
            }
            
        except Exception as e:
            logger.error(f"Error parsing JSON file {file_path}: {e}")
            return {
                "text": f"Error reading JSON file: {str(e)}",
                "structured": None,
                "summary": "Error reading JSON file"
            }


class DocxParser:
    """Parser for DOCX files."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            try:
                from docx import Document
                doc = Document(file_path)
                
                # Extract all text from paragraphs
                text_content = []
                for paragraph in doc.paragraphs:
                    if paragraph.text.strip():
                        text_content.append(paragraph.text.strip())
                
                text = "\n".join(text_content)
                
                # Count paragraphs and words
                paragraph_count = len([p for p in doc.paragraphs if p.text.strip()])
                
            except ImportError:
                logger.warning("python-docx not available. DOCX parsing limited to metadata.")
                text = f"DOCX file: {os.path.basename(file_path)}\n[DOCX text extraction requires python-docx]"
                paragraph_count = "unknown"
            
            # Truncate if too long
            if len(text) > MAX_TEXT_LENGTH:
                text = text[:MAX_TEXT_LENGTH] + "\n[... content truncated ...]"
            
            word_count = len(text.split())
            
            return {
                "text": text,
                "structured": {"paragraph_count": paragraph_count},
                "summary": f"DOCX with {paragraph_count} paragraphs, {word_count:,} words"
            }
            
        except Exception as e:
            logger.error(f"Error parsing DOCX file {file_path}: {e}")
            return {
                "text": f"Error reading DOCX file: {str(e)}",
                "structured": None,
                "summary": "Error reading DOCX file"
            }


class ExcelParser:
    """Parser for Excel files."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            import pandas as pd
            
            # Read all sheets
            excel_file = pd.ExcelFile(file_path)
            sheet_names = excel_file.sheet_names
            
            text_parts = [
                f"Excel File: {os.path.basename(file_path)}",
                f"Sheets: {len(sheet_names)} ({', '.join(sheet_names)})",
                ""
            ]
            
            structured_data = {"sheets": {}}
            
            # Parse each sheet (limit to first few)
            for i, sheet_name in enumerate(sheet_names[:3]):  # Limit to 3 sheets
                try:
                    df = pd.read_excel(file_path, sheet_name=sheet_name)
                    
                    # Add sheet info
                    text_parts.extend([
                        f"Sheet: {sheet_name}",
                        f"  Rows: {len(df):,}, Columns: {len(df.columns)}",
                        f"  Columns: {', '.join(df.columns.tolist()[:5])}{'...' if len(df.columns) > 5 else ''}",
                    ])
                    
                    # Add preview if not too large
                    if len(df) > 0 and len(df.columns) <= 10:
                        preview_df = df.head(5)
                        markdown_table = preview_df.to_markdown(index=False, tablefmt="grid")
                        text_parts.extend(["  Preview:", markdown_table, ""])
                    
                    structured_data["sheets"][sheet_name] = {
                        "row_count": len(df),
                        "column_count": len(df.columns),
                        "columns": df.columns.tolist()
                    }
                    
                except Exception as e:
                    text_parts.append(f"  Error reading sheet {sheet_name}: {str(e)}")
                    logger.warning(f"Error reading Excel sheet {sheet_name}: {e}")
            
            if len(sheet_names) > 3:
                text_parts.append(f"[... {len(sheet_names) - 3} more sheets not shown ...]")
            
            text = "\n".join(text_parts)
            
            total_rows = sum(data.get("row_count", 0) for data in structured_data["sheets"].values())
            
            return {
                "text": text,
                "structured": structured_data,
                "summary": f"Excel with {len(sheet_names)} sheets, {total_rows:,} total rows"
            }
            
        except Exception as e:
            logger.error(f"Error parsing Excel file {file_path}: {e}")
            return {
                "text": f"Error reading Excel file: {str(e)}",
                "structured": None,
                "summary": "Error reading Excel file"
            }


class ImageParser:
    """Parser for image files - currently returns basic metadata."""
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        try:
            # For now, return basic file info
            # TODO: Integrate with OpenAI Vision API for actual image description
            file_size = os.path.getsize(file_path)
            file_name = os.path.basename(file_path)
            
            # Try to get image dimensions if PIL is available
            dimensions = "unknown"
            try:
                from PIL import Image
                with Image.open(file_path) as img:
                    dimensions = f"{img.width}x{img.height}"
            except ImportError:
                logger.debug("PIL not available for image dimension detection")
            except Exception as e:
                logger.debug(f"Could not get image dimensions: {e}")
            
            text = f"Image File: {file_name}\nDimensions: {dimensions}\nSize: {file_size:,} bytes\n\n[Image content analysis requires vision API integration]"
            
            return {
                "text": text,
                "structured": {
                    "dimensions": dimensions,
                    "file_size": file_size
                },
                "summary": f"Image file ({dimensions}) - {file_name}"
            }
            
        except Exception as e:
            logger.error(f"Error parsing image file {file_path}: {e}")
            return {
                "text": f"Error reading image file: {str(e)}",
                "structured": None,
                "summary": "Error reading image file"
            }


# Parser Registry - maps file types to parser instances
PARSER_REGISTRY: Dict[FileType, FileParser] = {
    FileType.TXT: TextParser(),
    FileType.PDF: PDFParser(),
    FileType.CSV: CSVParser(),
    FileType.DOCX: DocxParser(),
    FileType.XLSX: ExcelParser(),
    FileType.JSON: JSONParser(),
    FileType.JPG: ImageParser(),
    FileType.JPEG: ImageParser(),
    FileType.PNG: ImageParser(),
    FileType.WEBP: ImageParser(),
}


def get_parser(file_path: str) -> FileParser:
    """Get appropriate parser for a file based on its extension."""
    ext = Path(file_path).suffix.lower()
    
    if not FileType.is_supported(ext):
        raise ValueError(f"Unsupported file type: {ext}")
    
    file_type = FileType(ext)
    return PARSER_REGISTRY[file_type] 