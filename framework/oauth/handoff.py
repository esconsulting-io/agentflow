"""Callback pages that hand an OAuth authorization code to the app that started the flow.

The provider callback is unauthenticated, so it never accepts a grant. It hands ``code`` and the flow id to the
app's completion URL, and the app completes the flow with an authenticated request as the initiating user.
"""

from __future__ import annotations

import json
import secrets
from urllib.parse import urlencode, urlsplit

from fastapi.responses import HTMLResponse


def _page_headers(*, script_nonce: str | None) -> dict[str, str]:
    content_security_policy = "default-src 'none'; frame-ancestors 'none'"
    if script_nonce is not None:
        content_security_policy += f"; script-src 'nonce-{script_nonce}'"
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": content_security_policy,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def _page_body(*, title: str, message: str, script: str = "") -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'><title>" + title + "</title></head>"
        "<body><main><h1>" + title + "</h1><p>" + message + "</p></main>" + script + "</body></html>"
    )


def oauth_callback_failure_page() -> HTMLResponse:
    """The page a callback shows when it cannot hand a code to the app."""
    return HTMLResponse(
        _page_body(title="Connection failed", message="Return to the app and try connecting again."),
        status_code=400,
        headers=_page_headers(script_nonce=None),
    )


def oauth_handoff_page(*, completion_url: str, message_type: str, fields: dict[str, str]) -> HTMLResponse:
    """Hand ``fields`` to the app at ``completion_url``.

    An opener receives a ``message_type`` message restricted to the completion URL's exact origin; otherwise the
    page navigates to the completion URL with the fields in its fragment, which browsers never send to servers or
    in referrers.
    """
    handoff = {"type": message_type, **fields}
    parsed_completion_url = urlsplit(completion_url)
    target_origin = f"{parsed_completion_url.scheme}://{parsed_completion_url.netloc}"
    redirect = completion_url + "#" + urlencode(fields)
    data = (
        json.dumps({"message": handoff, "origin": target_origin, "redirect": redirect})
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    script_nonce = secrets.token_urlsafe(16)
    script = (
        f"<script nonce='{script_nonce}'>const d={data};"
        "if(window.opener&&!window.opener.closed){window.opener.postMessage(d.message,d.origin);window.close();}"
        "else{window.location.replace(d.redirect);}</script>"
    )
    return HTMLResponse(
        _page_body(title="Finishing connection", message="Returning to the app to finish connecting.", script=script),
        status_code=200,
        headers=_page_headers(script_nonce=script_nonce),
    )


__all__ = ["oauth_callback_failure_page", "oauth_handoff_page"]
