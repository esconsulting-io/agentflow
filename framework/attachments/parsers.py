"""
Modular file parsers for different attachment types.

Each parser converts a file into structured text content that can be
injected into LLM context. Parsers follow a common protocol for consistency.
"""

import os
import json
import base64
import asyncio
from typing import Dict, Any, Protocol, Optional
from pathlib import Path

from framework.models.enums import FileType, SupportedModel
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Configuration constants
MAX_PREVIEW_ROWS = 10  # For CSV/Excel preview
MAX_TEXT_LENGTH = 100_000  # Max characters per file
MAX_IMAGE_SIZE = 20 * 1024 * 1024  # 20MB max for vision API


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
                    except (UnicodeDecodeError, UnicodeError):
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
    """Parser for image files with OpenAI vision analysis."""
    
    def __init__(self):
        """Initialize with vision analysis capability."""
        self._vision_enabled = self._check_vision_availability()
    
    def _check_vision_availability(self) -> bool:
        """Check if vision analysis is available."""
        try:
            # Check if we have the necessary dependencies
            import os
            return bool(os.getenv("OPENAI_API_KEY"))
        except Exception:
            return False
    
    def _encode_image_to_base64(self, file_path: str) -> Optional[str]:
        """Encode image to base64 for vision API."""
        try:
            with open(file_path, "rb") as image_file:
                return base64.b64encode(image_file.read()).decode('utf-8')
        except Exception as e:
            logger.error(f"Error encoding image to base64: {e}")
            return None
    
    def _get_image_mime_type(self, file_path: str) -> str:
        """Get MIME type for image file."""
        ext = Path(file_path).suffix.lower()
        mime_types = {
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg', 
            '.png': 'image/png',
            '.webp': 'image/webp'
        }
        return mime_types.get(ext, 'image/jpeg')
    
    async def _analyze_image_with_vision(self, file_path: str) -> Optional[str]:
        """Analyze image using OpenAI vision API."""
        if not self._vision_enabled:
            return None
            
        try:
            # Get the OpenAI client from the LLM service
            from openai import AsyncOpenAI
            import os
            
            api_key = os.getenv("OPENAI_API_KEY")
            if not api_key:
                logger.warning("OpenAI API key not found for vision analysis")
                return None
            
            # Encode image
            base64_image = self._encode_image_to_base64(file_path)
            if not base64_image:
                return None
            
            # Get file info
            file_name = os.path.basename(file_path)
            mime_type = self._get_image_mime_type(file_path)
            
            # Create OpenAI client
            client = AsyncOpenAI(api_key=api_key)
            
            # Prepare vision message with proper typing
            messages = [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Please analyze this image and provide a detailed description of what you see. Include any text that appears in the image, the overall scene, objects, people, colors, and any other relevant details that would be useful for someone who cannot see the image."
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime_type};base64,{base64_image}"
                            }
                        }
                    ]
                }
            ]
            
            # Make vision API call
            response = await client.chat.completions.create(
                model=SupportedModel.get_default_vision_model(),
                messages=messages,  # type: ignore
                max_tokens=500,
                temperature=0.1
            )
            
            if response.choices and response.choices[0].message.content:
                return response.choices[0].message.content.strip()
            
        except Exception as e:
            logger.error(f"Error analyzing image with vision API: {e}")
            
        return None
    
    def parse(self, file_path: str) -> Dict[str, Any]:
        """Parse image file with vision analysis."""
        try:
            file_size = os.path.getsize(file_path)
            file_name = os.path.basename(file_path)
            
            # Check file size limit for vision API
            if file_size > MAX_IMAGE_SIZE:
                logger.warning(f"Image {file_name} too large for vision analysis: {file_size:,} bytes")
                return self._parse_metadata_only(file_path, file_name, file_size)
            
            # Try to get image dimensions
            dimensions = "unknown"
            try:
                from PIL import Image
                with Image.open(file_path) as img:
                    dimensions = f"{img.width}x{img.height}"
            except ImportError:
                logger.debug("PIL not available for image dimension detection")
            except Exception as e:
                logger.debug(f"Could not get image dimensions: {e}")
            
            # Try vision analysis
            vision_analysis = None
            if self._vision_enabled:
                try:
                    # Run vision analysis in event loop
                    loop = asyncio.get_event_loop()
                    if loop.is_running():
                        # If we're already in an async context, we can't use asyncio.run()
                        # For now, fall back to metadata only in this case
                        logger.debug("Already in async context, skipping vision analysis")
                    else:
                        vision_analysis = asyncio.run(self._analyze_image_with_vision(file_path))
                except Exception as e:
                    logger.error(f"Error during vision analysis: {e}")
            
            # Build text content
            if vision_analysis:
                text_parts = [
                    f"Image File: {file_name}",
                    f"Dimensions: {dimensions}",
                    f"Size: {file_size:,} bytes",
                    "",
                    "AI Vision Analysis:",
                    vision_analysis
                ]
                summary = f"Image ({dimensions}) with AI analysis - {file_name}"
            else:
                text_parts = [
                    f"Image File: {file_name}",
                    f"Dimensions: {dimensions}",
                    f"Size: {file_size:,} bytes",
                    "",
                    "[Vision analysis not available - basic metadata only]"
                ]
                summary = f"Image file ({dimensions}) - {file_name}"
            
            text = "\n".join(text_parts)
            
            return {
                "text": text,
                "structured": {
                    "dimensions": dimensions,
                    "file_size": file_size,
                    "vision_analysis": vision_analysis,
                    "has_vision_analysis": vision_analysis is not None
                },
                "summary": summary
            }
            
        except Exception as e:
            logger.error(f"Error parsing image file {file_path}: {e}")
            return {
                "text": f"Error reading image file: {str(e)}",
                "structured": None,
                "summary": "Error reading image file"
            }
    
    def _parse_metadata_only(self, file_path: str, file_name: str, file_size: int) -> Dict[str, Any]:
        """Fallback to metadata-only parsing."""
        dimensions = "unknown"
        try:
            from PIL import Image
            with Image.open(file_path) as img:
                dimensions = f"{img.width}x{img.height}"
        except:
            pass
            
        text = f"Image File: {file_name}\nDimensions: {dimensions}\nSize: {file_size:,} bytes\n\n[Image too large for vision analysis or vision API unavailable]"
        
        return {
            "text": text,
            "structured": {
                "dimensions": dimensions,
                "file_size": file_size,
                "vision_analysis": None,
                "has_vision_analysis": False
            },
            "summary": f"Image file ({dimensions}) - {file_name}"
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