"""
Shared entity mention format block — single source of truth for mention syntax.

Mentions are inline entity references (accounts, contacts, opportunities, slack channels)
that the UI renders as interactive badges. Distinct from citations, which attribute sources.
"""

MENTIONS = """**Entity mentions:**
`<mention type="TYPE" id="ID" name="DISPLAY_NAME"></mention>`
Use mention tags when referencing known entities inline. The UI renders them as clickable interactive badges (like @-mentions).
Supported types:
- `account`: required `id`, `name`
- `contact`: required `id`, `name`
- `opportunity`: required `id`, `name`
- `channel`: required `id`, `name`
Use mentions naturally in prose — e.g. "The account <mention type=\"account\" id=\"abc\" name=\"Acme Corp\"></mention> renewed last month."
ID must come from tool output. Wrap attribute values in double quotes."""

__all__ = ["MENTIONS"]
