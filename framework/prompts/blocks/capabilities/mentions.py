"""
Shared entity mention format block — single source of truth for mention syntax.

Mentions are inline entity references (accounts, contacts, opportunities, slack channels)
that the UI renders as interactive badges. Distinct from citations, which attribute sources.
"""

from framework.prompts.block_registry import static_block

MENTIONS = static_block(
    "mentions",
    """**Entity mentions:**
`<mention type="TYPE" id="ID" name="DISPLAY_NAME" />`
Use mention tags when referencing known entities inline. The UI renders them as \
clickable interactive badges (like @-mentions).
Supported types:
- `account`: required `id`, `name`
- `contact`: required `id`, `name`
- `opportunity`: required `id`, `name`
- `channel`: required `id`, `name`
Use mentions naturally in prose — e.g. "The account \
<mention type=\\"account\\" id=\\"abc\\" name=\\"Acme Corp\\" /> renewed last month."
ID must come from tool output. Wrap attribute values in double quotes. Always use \
self-closing syntax (`/>`).""",
    category="capabilities",
    description="XML syntax for entity mentions in responses",
)

__all__ = ["MENTIONS"]
