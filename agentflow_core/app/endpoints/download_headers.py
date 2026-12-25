"""Safe response headers for authenticated original-file downloads."""

from typing import Literal
from urllib.parse import quote


def download_responses(*media_types: str) -> dict:
    return {
        200: {
            "description": "File download",
            "content": {mime: {"schema": {"type": "string", "format": "binary"}} for mime in media_types},
        }
    }


def content_disposition(filename: str, *, disposition: str) -> str:
    safe_name = str(filename or "attachment").replace("\r", "").replace("\n", "")
    safe_name = safe_name.replace("/", "_").replace("\\", "_").strip() or "attachment"
    ascii_name = safe_name.encode("ascii", "ignore").decode("ascii").replace('"', "_") or "attachment"
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(safe_name, safe='')}"


def download_headers(
    filename: str, media_type: str | None, *, disposition: Literal["inline", "attachment"] = "inline"
) -> dict[str, str]:
    """Reuse safe filename, cache and sniff handling for stored-file responses.

    HTML payloads force ``attachment`` to prevent the browser from rendering
    user-uploaded markup inline (XSS surface). ``X-Content-Type-Options:
    nosniff`` is set on every response so a wrong MIME never gets upgraded to
    HTML by the browser's content sniffer.
    """
    if media_type and media_type.startswith("text/html"):
        disposition = "attachment"
    return {
        "Content-Disposition": content_disposition(filename, disposition=disposition),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
