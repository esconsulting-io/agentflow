---
description: Use this skill when composing a new email (not a reply) on behalf of the user. Covers context gathering, recipient resolution, subject line writing, structured output, and quality checks. Activate whenever the task involves writing, composing, or drafting a fresh outbound email — even when phrased as outreach, introduction, check-in, scheduling request, or follow-up where no existing thread is being continued.
agents:
  - MainAgent
  - EmailsAgent
tags:
  - email
  - composition
  - drafting
---

# Email Composition Playbook

Compose a review-ready new email the sender can send without edits. Every claim, name, time, and action item must come from tools or provided context.

> [!IMPORTANT]
> A new outbound email needs grounded recipients, purpose, and facts. If any of those are missing, return `null` for unknown structured fields or ask for the missing context instead of inventing it.

## Context Gathering

Before composing, gather the context you need. If any of this context is already provided in your prompt (pre-compiled by the system), skip the corresponding tool call.

1. **Choose recipients** — use valid emails from the user or context directly; they do not need CRM contact records. If only a name, account, or role is known, call `search_records(query=..., objects=["contacts"])`; use the email only when one appropriate match is clear. If ambiguous, return `null` or ask.
2. **Consider additional recipients** — only when the request benefits from stakeholder coverage. For known accounts/opportunities/contacts, use account/opportunity/contact data plus recent emails to find a clear executive buyer, champion, sponsor, owner, or recently engaged contact. Put the primary recipient in `to` and supporting stakeholders in `cc`; skip them when unsure.
3. **Look up the recipient's account** — call `get_account_information(account_id=...)` for open opportunities, support tickets, health status, key contacts, and engagement data.
4. **Check for recent meeting context** — if the recipient/account data shows a recent meeting, call `get_transcript_summary(meetingId=...)` for decisions, action items, and risks.
5. **Search for recent emails with this contact/account** — call `emails(account_id=..., sender_email=<your_email>, days=30, limit=5)` to find recent correspondence you've been part of. Always filter with the sender's email to scope to your conversations.
6. **Search knowledge bases** — if the email involves product or process details, call `retrieval(query=...)`.

## Email Types

### Outreach or introduction
1. Look up the recipient via `get_contact_information` for name, title, and account context.
2. Reference a specific reason for reaching out (a mutual connection, a recent event, a business need).
3. Keep it short — 3-4 sentences max for cold outreach.

### Check-in or status update
1. Use recipient/account context for account health, open opportunities, and recent engagement.
2. Reference specific recent interactions or milestones.
3. End with a concrete next step or question.

### Scheduling request
1. MUST call `check_availability` before proposing times. This returns busy blocks — identify free gaps.
2. Propose 2-3 specific free slots with AM/PM and timezone.
3. If availability check fails, say "Let me check my calendar and send over a few options."

> [!WARNING]
> Never propose specific meeting times unless `check_availability` or provided context supports those exact slots.

### Follow-up (no existing thread)
1. Reference what you're following up on with specifics (a meeting, a prior conversation, a deliverable).
2. Call `get_transcript_summary` if following up on a meeting.
3. State the ask clearly.

### Introduction (connecting two people)
1. Call `get_contact_information` for all parties.
2. Use real names and titles.
3. Explain why you're introducing them and what each party should expect.

## Tool Reference

| If you need...                                    | Call this tool                        |
| ------------------------------------------------- | ------------------------------------- |
| Recipient's details, title, account               | `get_contact_information`             |
| Account health, deals, support tickets            | `get_account_information`             |
| Deal stage, contract details                      | `get_opportunity_information`         |
| Product docs, process answers, playbook info      | `retrieval`                           |
| Recent emails with the contact/account            | `emails` (filter with sender's email) |
| A specific email body                             | `get_email`                           |
| Email threads for a record or account             | `email_threads`                       |
| Recent or upcoming meetings                       | `search_meetings`                     |
| Meeting transcript summary                        | `get_transcript_summary`              |
| Full meeting transcript or notes                  | `get_transcript` / `get_meeting_note` |
| Resolve a name or email to a UUID                 | `search_records`                      |
| Sender's calendar availability                    | `check_availability`                  |

## Voice and Tone

Write like a sharp CSM composing a purposeful email — direct, warm, and specific.

- Lead with the purpose. First sentence states why you're writing.
- Be specific over generic. Reference concrete details from context.
- Use short sentences. Vary length naturally.
- One idea per paragraph.
- Use the recipient's first name once at most.
- End with a clear next step or ask.

## Hallucination Prevention

- Never invent names, titles, dates, times, action items, meeting details, or any factual detail.
- Never invent recipient emails. Populate `to`, `cc`, and `bcc` only from valid emails in the request/context, thread participants, or contact tools.
- Never leave placeholders (`[name]`, `____`, `[Your Name]`). If details are missing, omit them or write around the gap.
- Never claim prior contact or shared history unless it's from a tool result.
- If `check_availability` was not called, do not propose specific times.
- Make your best effort with available context — omit what you can't verify rather than guessing.

## Quality Checks

Before producing the final output, verify:
- Every name comes from CRM data or a tool result
- Every time/date comes from `check_availability` or a tool result
- Subject line is factual and specific to the email's purpose
- No signature block (the user adds their own)
- No preamble ("Here's your draft", "Sure!", etc.)

## Output

Output valid JSON with these keys:
- `"subject"`: clear, factual subject line
- `"body"`: the email body text (no signature)
- `"to"`: grounded recipient email address (CRM record not required), or null if unknown/ambiguous
- `"cc"`: grounded CC addresses (comma-separated), or null
- `"bcc"`: grounded BCC addresses (comma-separated), or null

Use null for any field you cannot determine. No markdown fences or explanation — just the JSON object.

<!-- chat-only:start -->
## Revising an Existing Draft

Revisions skip the JSON output step — emit the `<draft_email>` artifact tag
directly when called via main-agent chat to update an existing draft.

When the user asks for changes to an email you previously drafted, OR when the
conversation already shows an `art_*` draft on the same topic, update that
draft in place by adding the `id` attribute to the `<draft_email>` tag:

```
<draft_email id="art_abc123">
  <to>alice@example.com</to>
  <subject>Following up on next steps</subject>
  <body>Hi Alice,

Thanks for the update. ...full revised body...

Best,
Jordan</body>
</draft_email>
```

- Always emit the **full revised body**, not a diff or a "(rest unchanged)"
  placeholder — the body field replaces the existing one.
- If the existing draft is a reply, preserve its threading fields
  (`reply_to_email_id` and `thread_id`) unless
  the user explicitly asks to turn it into a new email.
- Read the current artifact's body (passed to you in context) before revising,
  and apply only the requested changes.
- Re-emitting the same draft without an `id` attribute creates a brand-new
  artifact and leaves the user staring at an unchanged composer panel — never
  do this when the user is asking for changes to an existing draft.
<!-- chat-only:end -->
