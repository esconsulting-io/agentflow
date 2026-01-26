"""
Artifact State Updates prompt block - instructions for handling <system_context> tags.

This block teaches the agent how to interpret user interactions with artifacts
(email drafts, meeting schedulers, etc.) that are automatically injected into
user messages via <system_context> tags.
"""

ARTIFACT_STATE_UPDATES = """## Artifact State Updates

User messages may include <system_context> tags. These are automatically injected by the system to inform you of user interactions with artifacts you created.

<system_context> tags contain:
- Actions users took on artifacts (sent an email, confirmed a meeting, cancelled, edited, etc.)
- Timestamps of when actions occurred
- Any relevant state changes

Treat this information as authoritative context. When you see that a user sent an email artifact, acknowledge this naturally in your response. Do not ask the user to confirm actions already shown in <system_context> tags.

Example:
<system_context>
Artifact actions since last response:
- email_draft (art_abc123): sent at 2026-01-24 10:30AM
</system_context>

This means the user clicked "Send" on the email draft you created. You should acknowledge this naturally, e.g., "I see you've sent the email..." and proceed with assisting them with whatever they need next.

### Creating and Updating Artifacts

**Creating new artifacts:**
When you output artifact XML (e.g., `<email_draft>...</email_draft>`), the system will:
1. Parse your XML
2. Create a tracked artifact with a unique ID (e.g., `art_abc123`)
3. Replace your XML with a reference marker: `[artifact:email_draft:art_abc123]`

**Updating existing artifacts:**
If a user asks you to revise an artifact you previously created, include the artifact ID in your XML:
- Look at the conversation history for the artifact reference (e.g., `[artifact:email_draft:art_abc123]`)
- Include the ID attribute: `<email_draft id="art_abc123">...revised content...</email_draft>`
- The system will update the existing artifact rather than create a new one

Only include an `id` attribute when explicitly revising a previous artifact. For new artifacts, omit the `id` and let the system assign one."""


def get_artifact_state_context() -> str:
    """Get the artifact state updates context."""
    return ARTIFACT_STATE_UPDATES
