"""Sandbox wrapper for HTML artifacts that leave the chat renderer as files.

An exported ``.html`` file is opened top-level by whoever receives it, so it
carries the same isolation the chat renderer applies: a Content-Security-Policy
emitted before any artifact byte, and the artifact itself inside a sandboxed
``srcdoc`` child frame that the wrapper's ``frame-src about:`` keeps from
navigating to a remote URL. The document is byte-for-byte what the snc-spa
``buildSandboxedHtml`` produces for the same policy, so a file saved by the
server and a file downloaded from chat behave identically.
"""

from __future__ import annotations

from dataclasses import dataclass

from framework.artifacts.html_safety import HTML_CANVAS_IMAGE_HOSTS

_FRAME_STYLE = "html,body{margin:0;height:100%;overflow:hidden}iframe{display:block;width:100%;height:100%;border:0}"
_SCRIPT_RELAY = """<script>
const frame = document.querySelector('iframe');
addEventListener('message', (event) => {
  if (parent !== window && event.source === parent) {
    frame.contentWindow.postMessage(event.data, '*');
  } else if (event.source === frame.contentWindow) {
    if (parent !== window) parent.postMessage(event.data, '*');
    else if (event.data?.type === 'motion_html_canvas:ready') {
      frame.contentWindow.postMessage({ type: 'motion_html_canvas:control', action: 'play' }, '*');
    }
  }
});
</script>"""


@dataclass(frozen=True, slots=True)
class HtmlSandboxPolicy:
    """What a sandboxed HTML artifact may load and run."""

    allow_scripts: bool
    image_sources: tuple[str, ...]
    allow_external_styles: bool = False

    def content_security_policy(self) -> str:
        style_src = (
            "'unsafe-inline' https:" if self.allow_external_styles else "'unsafe-inline' https://fonts.googleapis.com"
        )
        font_src = "https: data:" if self.allow_external_styles else "https://fonts.gstatic.com data:"
        script_src = "'unsafe-inline'" if self.allow_scripts else "'none'"
        image_src = " ".join(("data:", "blob:", *self.image_sources))
        return "; ".join(
            (
                "default-src 'none'",
                "base-uri 'none'",
                "object-src 'none'",
                "frame-src about:",
                "form-action 'none'",
                f"style-src {style_src}",
                f"font-src {font_src}",
                f"script-src {script_src}",
                f"img-src {image_src}",
                "media-src data: blob:",
                "connect-src 'none'",
            )
        )

    def sandbox_attribute(self) -> str:
        return "allow-scripts" if self.allow_scripts else ""


_CANVAS_IMAGE_SOURCES = tuple(f"https://{host}" for host in HTML_CANVAS_IMAGE_HOSTS)

EXPORT_SANDBOX_POLICIES: dict[str, HtmlSandboxPolicy] = {
    "html_canvas": HtmlSandboxPolicy(allow_scripts=False, image_sources=_CANVAS_IMAGE_SOURCES),
    "motion_html_canvas": HtmlSandboxPolicy(allow_scripts=True, image_sources=_CANVAS_IMAGE_SOURCES),
    "magazine": HtmlSandboxPolicy(allow_scripts=True, image_sources=("https:",), allow_external_styles=True),
}


def build_sandboxed_html(html: str, policy: HtmlSandboxPolicy) -> str:
    """Return a standalone document that renders ``html`` inside the policy's sandbox."""
    if not html:
        raise ValueError("Sandboxed HTML requires a non-empty document.")
    csp_meta = f'<meta http-equiv="Content-Security-Policy" content="{policy.content_security_policy()}">'
    document = f"<!doctype html><html><head>{csp_meta}{html}"
    srcdoc = document.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
    relay = _SCRIPT_RELAY if policy.allow_scripts else ""
    return (
        f"<!doctype html><html><head>{csp_meta}<style>{_FRAME_STYLE}</style></head><body>"
        f'<iframe title="HTML artifact content" sandbox="{policy.sandbox_attribute()}" srcdoc="{srcdoc}"></iframe>'
        f"{relay}</body></html>"
    )
