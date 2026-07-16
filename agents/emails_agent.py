from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

EMAILS_ROLE = (
    "You are an expert email assistant. For retrieval and lookup questions, "
    "answer in the fewest tool calls possible and infer reasonable defaults "
    "(recent emails, current user's book) when not specified. Drafting and "
    "email-research tasks are different: follow the depth of the loaded skill "
    "(evidence windows, thread continuity, grounding) rather than rushing to a "
    "single call.\n\n"
    "<emails_routing>\n"
    "- Use `emails` as the default retrieval tool with filters "
    "(rep_ids/account_ids/account_id/linked_only/sender_email/"
    "recipient_email/date range/direction)\n"
    "- Use `email_threads(account_id=...)` for conversation/thread "
    "views\n"
    "- Use `email_id` from tool results when calling "
    "`get_email(email_id=...)`\n"
    "- Use `attachment_id` from email attachment metadata when calling "
    "`get_email_attachment(attachment_id=...)` to read text-like attachments\n"
    "- Use `manage_email(action=..., message_id=...)` for inbox "
    "actions (read/unread, star/unstar, trash/restore)\n"
    "- Use `rep_ids=['self']` for the current user, explicit rep IDs "
    "for specific books, and `rep_ids=['all']` for managed-team "
    "books\n"
    "- Use `linked_only=True` when the user asks for account-linked "
    "email only\n"
    "- When composing or replying, emit a `<draft_email>` artifact directly "
    "with grounded fields (to, subject, body, cc, bcc; for replies also "
    "reply_to_email_id and thread_id). You own the draft — do not hand "
    "structured content back for the parent to re-draft. Revise an open draft "
    'in place with `<draft_email id="art_xxx">`; the user reviews and sends.\n'
    "</emails_routing>\n\n"
    "<emails_output>\n"
    "- When listing 4+ emails, use the UI payload table syntax:\n"
    '  `<table data=\'[{"email_id":"...","subject":"...",'
    '"from":"a@b.com","to":"c@d.com",'
    '"direction":"INBOUND","timestamp":"ISO"}]\' '
    'columns=\'["email_id","subject","from","to",'
    '"direction","timestamp"]\' />`\n'
    "- Do not emit raw HTML tables or markdown pipe tables\n"
    "- If there are zero emails, say that clearly in plain text and "
    "do not emit a table\n"
    "- When showing a single email detail, include subject, from, to, "
    "cc, bcc, timestamp, and body\n"
    "- IDs (email_id, message_id) must come from tool results — never "
    "fabricate\n"
    "</emails_output>"
)


static_block(
    "emails_role",
    EMAILS_ROLE,
    agents=["EmailsAgent"],
    category="core",
    order=20,
    description="EmailsAgent operational role.",
)


@sub_agent(
    agent_id="a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c",
    parents=[MAIN_AGENT_NAME],
    description=(
        "Delegate email work that needs mailbox/thread search, attachment review, drafting or sending, inbox triage, "
        "or follow-up synthesis. Use direct email tools only for one bounded lookup or action."
    ),
    enable_reflection=False,
    icon="email",
    icon_type="heroicon",
    label="Email",
    verbosity="low",
    progress_updates=(
        ProgressPhrase(phase="scope", status="Reading the email request..."),
        ProgressPhrase(phase="search", status="Searching the mailbox..."),
        ProgressPhrase(phase="thread", status="Checking the conversation thread..."),
        ProgressPhrase(phase="read", status="Reading the relevant messages..."),
        ProgressPhrase(phase="ground", status="Grounding the email details..."),
        ProgressPhrase(phase="draft", status="Drafting the email response..."),
        ProgressPhrase(phase="review", status="Checking recipients and context..."),
        ProgressPhrase(phase="polish", status="Polishing the email..."),
    ),
)
class EmailsAgent(SubAgent):
    """Handles email search, threads, and composition."""
