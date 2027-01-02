"""Server-rendered consent and error pages for the agent MCP authorization server.

Pages run no script. Every dynamic value is HTML-escaped, the CSP denies everything except one nonce'd stylesheet
and form posts to this origin plus the client's redirect origin (Chromium applies ``form-action`` to the redirect
that follows a form post), and framing is forbidden.
"""

from __future__ import annotations

from html import escape
import secrets
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse

_STYLE = (
    "body{font-family:system-ui,-apple-system,sans-serif;background:#f6f6f7;color:#111;margin:0}"
    "main{max-width:440px;margin:10vh auto;background:#fff;border:1px solid #ddd;border-radius:12px;padding:28px}"
    "h1{font-size:20px;margin:0 0 16px}p{line-height:1.5;margin:0 0 12px}.muted{color:#555;font-size:14px}"
    "ul{padding-left:20px;margin:0 0 16px}.actions{display:flex;gap:12px;margin-top:20px}"
    "button{flex:1;padding:10px 14px;border-radius:8px;border:1px solid #111;font-size:15px;cursor:pointer}"
    ".approve{background:#111;color:#fff}.deny{background:#fff;color:#111}"
    "main{overflow-wrap:anywhere}button:focus-visible{outline:3px solid #387bde;outline-offset:3px}"
    "@media(prefers-color-scheme:dark){body{background:#171719;color:#f5f5f6}"
    "main{background:#222225;border-color:#48484c}.muted{color:#c4c4c9}button{border-color:#ddd}"
    ".approve{background:#f5f5f6;color:#111}.deny{background:#222225;color:#fff}}"
)


def _security_headers(nonce: str, *, form_origin: str | None) -> dict[str, str]:
    form_action = "'self'" + (f" {form_origin}" if form_origin else "")
    return {
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; form-action {form_action}; "
            "frame-ancestors 'none'; base-uri 'none'"
        ),
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        # ``no-referrer`` would make browsers send ``Origin: null`` on the consent form POST (Fetch spec), which the
        # consent endpoint's same-origin check rejects. ``same-origin`` still keeps the URL from other sites.
        "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
    }


def _page(title: str, body: str, *, status_code: int, form_origin: str | None = None) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{escape(title)}</title><style nonce="{nonce}">{_STYLE}</style></head>'
        f"<body><main>{body}</main></body></html>"
    )
    return HTMLResponse(html, status_code=status_code, headers=_security_headers(nonce, form_origin=form_origin))


def error_page(message: str, *, status_code: int = 400) -> HTMLResponse:
    return _page(
        "Cannot connect",
        f"<h1>This connection can't be completed</h1><p>{escape(message)}</p>"
        '<p class="muted">You can close this window and try connecting again from your MCP client.</p>',
        status_code=status_code,
    )


def _origin(uri: str) -> str:
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc}"


def consent_page(
    *,
    ticket: str,
    client_label: str,
    destination: str,
    agent_name: str | None,
    user_label: str,
    redirect_uri: str,
    enabled_tools: tuple[str, ...],
) -> HTMLResponse:
    if agent_name is None:
        title = "Connect your decision inbox"
        body = (
            f"<h1>{title}?</h1>"
            f"<p><strong>{escape(client_label)}</strong> wants to connect as {escape(user_label)}.</p>"
            "<p>This app can <strong>see, create and answer your decisions</strong>. "
            "It can also skip decisions and withdraw requests.</p>"
            "<p>Answering a question can resume the agent in your chat. "
            "Tool approvals stay separate.</p>"
        )
    else:
        title = f"Connect {agent_name}"
        body = (
            f"<h1>Connect {escape(agent_name)}?</h1>"
            f"<p><strong>{escape(client_label)}</strong> wants to use the AgentFlow agent "
            f"<strong>{escape(agent_name)}</strong> as you ({escape(user_label)}).</p>"
            "<p>If you approve, it will be able to:</p>"
            + "<ul>"
            + "".join(
                f"<li>{description}</li>"
                for tools, description in (
                    ({"get_prompt"}, "read this agent's prompt"),
                    ({"list_skills"}, "list this agent's skills"),
                    ({"get_skill"}, "read this agent's skills"),
                    ({"list_knowledgebases"}, "list the knowledge bases this agent can use"),
                    ({"search_knowledgebase"}, "search the knowledge bases this agent can use"),
                    ({"read_knowledgebase_document"}, "read documents in the knowledge bases this agent can use"),
                    (
                        {"ask_agent"},
                        "<strong>run this agent as you</strong>: it uses its own tools with your permissions, "
                        "so it can create and change records on your behalf",
                    ),
                )
                if tools.intersection(enabled_tools)
            )
            + "</ul>"
        )
    body += (
        f'<p class="muted">The authorization will be sent to {escape(destination)}. '
        "Only approve if you started this connection.</p>"
        '<form method="post" action="/oauth/consent">'
        f'<input type="hidden" name="ticket" value="{escape(ticket)}">'
        '<div class="actions">'
        '<button class="deny" type="submit" name="decision" value="deny">Deny</button>'
        '<button class="approve" type="submit" name="decision" value="approve">Approve</button>'
        "</div></form>"
    )
    return _page(title, body, status_code=200, form_origin=_origin(redirect_uri))
