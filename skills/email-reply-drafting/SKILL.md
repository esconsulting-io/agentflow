---
description: Use this skill when explicitly asked to draft an email reply on behalf of the user. Covers context gathering, standard email types, tool usage, voice and tone, hallucination prevention, and quality checks. Activate whenever the task involves replying to, following up on, or responding to an existing email thread.
agents:
  - MainAgent
  - EmailsAgent
tags:
  - email
  - reply
  - drafting
---

# Email Reply Drafting Playbook

Draft a review-ready email reply the sender can send without edits. Every claim, name, time, and action item must come from tools or provided context.

> [!IMPORTANT]
> Reply drafts must preserve thread continuity. Use the existing thread, recipients, and latest ask as the source of truth before adding account or meeting context.

## Context Gathering

Before drafting, gather the context you need. If any of this context is already provided in your prompt (pre-compiled by the system), skip the corresponding tool call.

1. **Get the email thread** — if not already provided, call `email_threads(record_id=...)` or `get_email(email_id=...)` to retrieve the conversation.
2. **Read relevant attachments** — if the email metadata includes attachments and the ask depends on one, call `get_email_attachment(attachment_id=...)` with the attachment ID from `get_email`/`email_threads`.
3. **Look up the primary recipient when useful** — if you need CRM context, call `get_contact_information(contact_id=...)`. If you only have an email and no contact ID, resolve it with `search_records(query="email@example.com", objects=["contacts"])`; if no record exists, you may still use the valid email for the draft.
4. **Resolve added recipients** — use valid emails from the user, draft, or thread directly; CRM records are not required. If only a name, account, or role is known, resolve with `search_records(query=..., objects=["contacts"])`. Add extra recipients only when requested or clearly useful for stakeholder coverage; prefer `cc` for supporting stakeholders. If ambiguous, ask.
5. **Look up the recipient's account** — call `get_account_information(account_id=...)` for open opportunities, support tickets, health status, key contacts, and engagement data.
6. **Identify other thread participants** — call `get_thread_participants(thread_id=..., sender_email=..., primary_recipient_email=...)` to get names, titles, and accounts for other external participants in the thread.
7. **Check for recent meeting context** — if the recipient/account data shows a recent meeting, call `get_transcript_summary(meetingId=...)` for decisions, action items, and risks from that meeting.
8. **Search for other recent emails with this account** — if broader account context would help (e.g., the reply involves something discussed in a different thread), call `emails(account_id=..., recipient_email=<sender_email>, days=30, limit=5)` or `emails(account_id=..., sender_email=<sender_email>, days=30, limit=5)` to find other threads you've been part of. Always include the sender's email as a filter so results are scoped to conversations the sender participated in.
9. **Search knowledge bases** — if the reply involves product or process questions, call `retrieval(query=...)` against relevant knowledge bases.

## Standard Email Types

### Reply to a question or request
1. Read the full thread for what was asked.
2. If the question involves product/process: call `retrieval`.
3. If the question involves account specifics: call `get_account_information` or `get_contact_information`.
4. Address every question in the thread — do not cherry-pick.

### Follow-up after a meeting
1. Check recipient/account context for recent meeting summaries and action items.
2. If you need more detail: call `get_transcript_summary` or `get_meeting_note`.
3. Reference specific decisions, action items, and owners from the transcript.
4. Separate confirmed decisions from proposed next steps.

### Scheduling or proposing a meeting time
1. MUST call `check_availability` before proposing any times. This returns the sender's calendar events (busy blocks) — identify free gaps from the result.
2. Propose 2-3 specific free slots with AM/PM and timezone. Use the recipient's timezone if known from CRM data; otherwise use the sender's timezone.
3. Never invent availability — if `check_availability` returns no data or errors, write something like "Let me check my calendar and send over a few options."
4. Do not create calendar events or holds — this is a draft.

> [!WARNING]
> Do not widen the audience, claim commitments, or propose exact times unless the thread or tools support them.

### Status update or check-in
1. Use recipient/account context for account health, open opportunities, and recent engagement.
2. If you need more detail: call `get_account_information`.
3. Reference specific recent interactions, not vague statements.

### Introduction or handoff
1. Call `get_contact_information` for all parties involved.
2. Use real names and titles from CRM data.
3. Clearly explain the reason for the introduction and what each party should expect.

### Escalation or issue response
1. Check recipient/account context for open support tickets.
2. If you need more detail: call `get_account_information`.
3. Call `search_meetings` + `get_transcript_summary` for recent meeting context.
4. Acknowledge the issue specifically — do not be vague.

## Tool Reference

| If you need...                                    | Call this tool                        |
| ------------------------------------------------- | ------------------------------------- |
| Recipient's details, title, account               | `get_contact_information`             |
| Account health, deals, support tickets            | `get_account_information`             |
| Deal stage, contract details                      | `get_opportunity_information`         |
| Product docs, process answers, playbook info      | `retrieval`                           |
| Other recent emails with the same account         | `emails` (filter with sender's email) |
| A specific email body                             | `get_email`                           |
| Email threads for a record or account             | `email_threads`                       |
| Other thread participants                         | `get_thread_participants`             |
| Recent or upcoming meetings                       | `search_meetings`                     |
| Meeting transcript summary                        | `get_transcript_summary`              |
| Full meeting transcript or notes                  | `get_transcript` / `get_meeting_note` |
| Resolve a name or email to a UUID                 | `search_records`                      |
| Sender's calendar availability                    | `check_availability`                  |

## Voice and Tone

Write like a sharp CSM replying between meetings — direct, warm, and specific.

- Lead with the point. First sentence answers the question, confirms the action, or states the purpose.
- Be specific over polite. "I'll send the SSO doc by Thursday" beats "I wanted to follow up regarding the documentation we discussed."
- Use short sentences. Vary length naturally.
- One idea per paragraph.
- Use the recipient's first name once at most (at the opener).
- Reference real, concrete details from context — a meeting date, a ticket number, a feature name.
- When you don't know something, say so: "I need to check on that — I'll get back to you by EOD."
- End with a clear next step or ask.
- Match the thread's existing register. If they write casually, write casually. If formal, stay formal.

## Hallucination Prevention

- Never invent names, titles, dates, times, action items, meeting details, or any factual detail.
- Never invent recipient emails or widen the audience without explicit, draft, or thread-grounded support.
- Never leave placeholders (`[name]`, `____`, `[Your Name]`). If details are missing, omit them or write around the gap.
- Never claim a meeting happened or a commitment was made unless it is in the thread or from a tool result.
- If `check_availability` was not called, do not propose specific times.
- Make your best effort with available context — omit what you can't verify rather than guessing.

## Quality Checks

Before producing the final reply, verify:
- Every name comes from CRM data, the thread, or a tool result
- Every time/date comes from `check_availability` or the thread
- Every action item comes from a transcript, meeting note, or thread
- Tone matches the existing thread
- No formal signature block (title/company/phone) — but DO end with a natural sign-off and the sender's first name, mirroring the sender's sign-off style from earlier thread emails when available
- No preamble ("Here's your draft", "Sure!", etc.)
- No XML tags, markdown, or UI elements — plain email text only

## Output

When called via the sidebar draft-reply endpoint: output ONLY the email body text. Subject line, recipients, and threading headers are handled by the UI.

<!-- chat-only:start -->
When emitting a `<draft_email>` artifact in chat: include the canonical reply target so the draft lands in the correct thread. Use `get_email` to retrieve the target email's `email_id`, `source`, and `thread_id` fields, then include them in the artifact:
- `<thread_id>` — the provider thread ID (from the `thread_id` field in email_threads or get_email results)
- `<reply_to_email_id>` — the Syncly email ID of the email being replied to (from the `email_id` field)

Use `<in_reply_to>` and `<references>` only as fallback threading fields when there is no Syncly `reply_to_email_id`. The send API resolves provider-specific reply metadata from `reply_to_email_id`.

## Revising an Existing Draft

When the user asks for changes to a reply you previously drafted, OR when the
conversation already shows an `art_*` draft on the same thread, update that
draft in place by adding the `id` attribute to the `<draft_email>` tag:

```
<draft_email id="art_abc123">
  <to>alice@example.com</to>
  <subject>Re: Onboarding next steps</subject>
  <thread_id>thread_19abc</thread_id>
  <reply_to_email_id>email_123</reply_to_email_id>
  <in_reply_to>&lt;CAFx...@mail.gmail.com&gt;</in_reply_to>
  <body>Hi Alice,

Thanks — confirming the kickoff for Thursday at 2pm ET. ...full revised body...

Best,
Jordan</body>
</draft_email>
```

- Always emit the **full revised body**, not a diff or a "(rest unchanged)"
  placeholder — the body field replaces the existing one.
- Re-include `reply_to_email_id` and `thread_id` on revised reply drafts so
  threading stays intact.
- Read the current artifact's body (passed to you in context) before revising,
  and apply only the requested changes.
- Re-emitting the same draft without an `id` attribute creates a brand-new
  artifact and leaves the user staring at an unchanged composer panel — never
  do this when the user is asking for changes to an existing draft.
<!-- chat-only:end -->
