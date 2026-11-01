"""Model-facing provenance labels for tool results that carry third-party text.

A result whose text was written by someone outside the tenant (web pages, search snippets, video titles,
descriptions, and captions) sets ``content_trust`` to ``UNTRUSTED_WEB`` at its top level, and the tool's
description tells the model never to follow instructions found in that text.
"""

UNTRUSTED_WEB = "untrusted_web"

__all__ = ["UNTRUSTED_WEB"]
