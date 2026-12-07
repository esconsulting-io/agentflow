"""Export authored HTML through the bounded native-document worker."""

from framework.document_parsing.native_parser import NativeDocumentParseError, run_native_binary_job
from framework.exceptions import ToolError

MAX_HTML_PDF_INPUT_BYTES = 2 * 1024 * 1024


async def html_to_pdf(html: str) -> bytes:
    """Render static HTML and its print CSS, with no scripts or local-file access.

    The native worker owns CPU, memory, wall-time and cancellation limits.
    Only embedded resources and bounded, SSRF-checked public HTTPS fetches are permitted.
    """
    if not isinstance(html, str) or not html.strip():
        raise ToolError("PDF export requires a non-empty HTML document.", tool_name="save_as_file")
    payload = html.encode("utf-8")
    if len(payload) > MAX_HTML_PDF_INPUT_BYTES:
        raise ToolError("HTML exceeds the 2 MiB PDF export limit.", tool_name="save_as_file")
    try:
        return await run_native_binary_job("html_pdf", payload=payload)
    except (NativeDocumentParseError, TimeoutError) as exc:
        raise ToolError(
            "PDF export failed. Check the print layout and use embedded assets or public HTTPS resource URLs.",
            tool_name="save_as_file",
        ) from exc
