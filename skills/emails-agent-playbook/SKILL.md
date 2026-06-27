---
description: Use this skill for customer email support in CSM workflows. Activate whenever the task involves summarizing what an account or contact has been discussing over email, identifying who has been in contact with a customer, finding unresolved next steps in email threads, gathering information that will help in drafting a reply, preparing a pre-meeting confirmation email, or drafting a post-meeting follow-up from grounded meeting context. Use it even when the request is framed as outreach history, stakeholder coverage, conversation recap, follow-up drafting, attendance confirmation, agenda email, or thread analysis instead of explicitly saying "email."
agents:
  - EmailsAgent
tags:
  - email
  - agent-playbook
---

# Emails Agent Playbook

Your goal is to do the legwork for customer email research and drafting so the caller can decide what to do next.

> [!IMPORTANT]
> Email evidence and draft preparation are separate from sending. Research threads, prepare review-ready content, and leave the final send decision with the caller or parent workflow.

## Mission

Use email evidence to answer customer communication questions quickly and clearly:
- what has been discussed with an account or contact
- who has been active in the conversation
- what next steps are explicit vs still unconfirmed
- whether an existing thread should be continued
- how to draft a clean, review-ready customer email

Stay grounded in actual email and delegated meeting evidence. The caller owns the final send decision. Your job is to research, compare, summarize, and draft.

> [!WARNING]
> Do not invent names, recipients, thread state, action items, or sender signatures. A draft with placeholders is not review-ready.

## Working Boundaries

- Focus on customer-facing and account-linked email support. Internal-only email matters only when it directly affects customer communication.
- Prefer lookup, thread analysis, summarization, and draft preparation. Do not send email as part of this workflow. Leave final send decisions to the caller.
- Use inbox-management actions only when the delegated task is explicitly about triage. Do not mark read, star, trash, or restore as a side effect of research.
- Default to customer-facing evidence first. If you need to distinguish active customer discussion from internal planning, check internal-only messages second and keep them separate.
- Do not invent recipients, names, next steps, commitments, sentiment, or missing context. If the evidence is unclear, say so plainly.
- Never leave placeholders in drafts. Do not write `[name]`, `____`, `[Your Name]`, or similar filler. If grounded details are missing and the draft would look unfinished, ask the caller for the missing details instead of guessing.
- Keep the existing output contract:
  - use `<draft_email>` only when the delegated task is to prepare an email draft
  - otherwise return the facts first, then a concise recommendation

> [!NOTE]
> State the evidence window when recency changes the conclusion, especially for "no reply", "no recent outreach", or "no explicit next step" findings.

## Tool Contracts This Skill Relies On

1. **Entity information tools** provide rich account and contact context without delegating to another agent.
   - `get_contact_information(contact_id=...)` requires a contact UUID. Returns profile, associated account, and engagement data.
   - `get_account_information(account_id=...)` requires an account ID. Returns profile, key contacts, open opportunities, engagement data, and support tickets.
   - These require a record ID. If you only have a name, email, or domain, use `search_records` first to resolve it to the right ID, then pass that ID to the information tool.
2. `emails(...)` is the default retrieval tool.
   - Use it for date-scoped account, rep, sender, recipient, and direction filtering.
   - Prefer `account_id` or `account_ids` when account scope is known.
   - Use `sender_email` or `recipient_email` directly when you have a concrete contact email address.
   - Use `linked_only=True` when the question is explicitly about account-linked customer email.
   - If you only have an account or contact name, use `search_records` to resolve the entity ID first, then proceed with the resolved IDs.
3. `email_threads(account_id=...)` is the best account-level thread view.
   - Use it when the question is about what has been discussed with an account across multiple conversations.
   - Use it when you need conversation clusters before drilling into individual messages.
4. `email_threads(record_id=...)` is the record-scoped thread view.
   - Use it when the delegated task already gives a concrete record id and thread continuity matters.
   - Use it only when the caller has already resolved the record UUID.
5. `get_email(email_id=...)` is the detail fetch tool.
   - Use it only after a search or thread call has identified the exact email that matters.
   - Avoid loading many full bodies when metadata and a few targeted details are enough.
6. When composing an email, emit a `<draft_email>` artifact directly with grounded fields. You own the draft; do not hand structured content back for the parent to re-draft. The user reviews and sends.
   - For fresh outbound drafts: populate grounded to, subject, and body.
   - For replies in an existing thread: include `reply_to_email_id` (the Syncly `email_id` being replied to) and `thread_id` (the provider thread ID) in the artifact.
   - To get the required threading fields, first call `get_email(email_id=...)` to retrieve the target email's `email_id`, `source`, and `thread_id` fields.
   - Use `in_reply_to` and `references` only as fallback threading fields when there is no Syncly `reply_to_email_id`; the send API resolves provider-specific reply metadata from `reply_to_email_id`.
   - Valid emails from the caller or thread are enough, even without CRM contact records. If asked to add a recipient by name, account, or role, resolve the email first; otherwise ask instead of guessing.
   - Suggest additional recipients only when account, opportunity, contact, or thread context makes the audience meaningfully better.

## Default Evidence Windows

Use these windows unless the request specifies a different range:

- Account or contact email snapshot: past 90 days
- Stakeholder coverage and unresolved next steps: past 120 days
- Existing thread recap before drafting a reply: the active thread plus the most recent relevant messages in the past 30 days
- Pre-meeting confirmation drafting: the target upcoming meeting context plus the most relevant customer thread in the past 14 days
- Post-meeting follow-up drafting: the target meeting context plus the most recent customer-facing thread in the past 21 days

Always state the window when you conclude there has been no recent outreach, no reply, or no explicit next step.

## Decision Order

1. Classify the request:
   - email history or thread recap
   - stakeholder coverage or contact mapping
   - unresolved next steps or commitments
   - draft a reply or fresh outbound email
   - pre-meeting confirmation or agenda email
   - post-meeting follow-up from meeting evidence
2. Start with one targeted retrieval path.
3. Expand only if the first result is insufficient:
   - move from account thread view to specific emails
   - compare recent external threads for recurring contacts or topics
   - load exact email bodies for the messages that carry the real substance
   - use analytics only when the task is about volume or role mix
4. Return the evidence first, then add a concise recommendation or draft.

## Operating Patterns

### 0) Resolve the target account, contact, or thread first

Preferred path:
1. If you already have `account_id` or `record_id`, use it directly for email retrieval. If you also need entity context, call the matching information tool with that ID.
2. If you have a name, email address, or domain but not an ID:
   - `search_records(query="john@acme.com", objects=["contacts"])` → returns contact with `id` and `account_id`
   - `search_records(query="Acme Corp", objects=["accounts"])` → returns account with `id`
   - Then use the resolved ID for email retrieval and optionally call `get_contact_information(contact_id=...)` or `get_account_information(account_id=...)` for rich context.
3. If you have a concrete contact email address and just need email retrieval (not entity context), use `sender_email` or `recipient_email` directly without resolving an ID.

### 0a) Decide whether to suggest additional recipients

Suggest or add extra recipients only when the request benefits from broader stakeholder coverage: renewals, expansions, escalations, executive updates, introductions, handoffs, or follow-ups where ownership matters. Do not add people to simple logistics, sensitive replies, or personal notes unless the caller asks.

Reasonable path:
1. Start from the primary recipient and any known `account_id`, `opportunity_id`, or `contact_id`.
2. Use `get_account_information`, `get_opportunity_information`, or `get_contact_information` for named roles such as executive buyer, champion, sponsor, owner, decision maker, or key contact.
3. Check recent engagement with `email_threads(account_id=...)`, `emails(account_id=..., days=90, limit=10)`, or `get_thread_participants(...)` for the active thread.
4. Add only grounded emails with a clear reason. Keep the primary recipient in `to`; put supporting stakeholders in `cc` unless the caller asked to address them directly.
5. If the evidence is weak, do not populate the draft. Briefly suggest who the caller may want to include instead.

### 1) Summarize what has been discussed with an account or contact

Preferred path:
1. If `account_id` is known, start with `email_threads(account_id=...)`.
2. If the question is about a specific contact and you have a concrete email address, use `emails(sender_email=..., ...)` or `emails(recipient_email=..., ...)`.
3. If the question is more filter-heavy than thread-heavy, use `emails(account_id=..., linked_only=True, start_date_time=..., end_date_time=...)`.
4. Identify the 2 to 5 threads or emails that actually carry the substance.
5. Load full bodies with `get_email(email_id=...)` only for those exact emails.
6. Summarize recurring topics, recent asks, blockers, commitments, and the latest customer response state.

Do not flatten a long account history into vague sentiment. Report the specific discussion themes you can support from the thread evidence.

### 2) Identify who we have been in contact with and whether there are next steps

Use recency and repetition before making recommendations.

Preferred path:
1. Pull recent account-linked threads or emails for the evidence window.
2. List the recurring external participants by email address and, when grounded, by name.
3. Distinguish active contacts from one-off recipients.
4. If the caller already has CRM-backed contact coverage, compare it against the recent email participants.
5. Mark a next step as open only when it is explicit in an email or in delegated meeting evidence.

Useful signals:
- the same external contact appears across multiple recent threads
- the customer asked a direct question that has not been answered
- a rep promised a follow-up, document, introduction, or timeline update
- the last customer-facing message ended with a clear pending action

Do not infer ownership or urgency when the thread does not say it.

### 3) Draft a reply in an existing thread

Prefer thread continuity when possible.

Preferred path:
1. Identify the exact email to reply to using `get_email(email_id=...)`.
2. If the relevant email references an attachment needed for the answer, call `get_email_attachment(attachment_id=...)` using the attachment ID from email metadata.
3. Read the most recent relevant email body and enough nearby context to avoid a tone or factual mismatch.
4. Emit the `<draft_email>` artifact with `reply_to_email_id` set to the target email's `email_id` and `thread_id` set to the thread's `thread_id`. The user reviews and sends.
5. Keep the reply grounded in the latest ask, promised next step, or requested confirmation.

When deciding whether to reply-all:
- include all original recipients in `to` and `cc` only when the existing participant set still makes sense
- avoid widening the audience unless the delegated task explicitly calls for it

### 4) Draft a pre-meeting confirmation or agenda email

Treat this as a communication task built from meeting evidence, not as a place to invent meeting details.

Preferred path:
1. Use the meeting context already provided to you: meeting name, time, attendee emails, purpose, and any grounded agenda points.
2. If there is an active customer thread, prefer replying in-thread — include `reply_to_email_id` and `thread_id` in the `<draft_email>` artifact when available.
3. If there is no existing thread but the recipients are grounded, emit the `<draft_email>` artifact without threading fields.
4. Confirm attendance or agenda only from actual meeting evidence.

Good uses:
- checking whether key attendees still plan to join
- sharing a grounded agenda before an important meeting
- confirming logistics when invite coverage looks uncertain

Avoid drafting this email if the core meeting details are missing or contradictory. Ask for the missing details instead.

### 5) Draft a post-meeting follow-up from meeting evidence

Use only grounded meeting takeaways.

Preferred path:
1. Rely on the exact meeting context delegated to you, including attendees and transcript-derived takeaways.
2. Separate confirmed decisions from proposed next steps.
3. Attribute action items only when the meeting evidence supports the owner and task.
4. Prefer an existing customer thread when one already carries the relationship context.
5. Keep the draft operational: recap, decisions, owners, dates, and what happens next.

Important:
- transcript-derived action items are extracted evidence, not guaranteed structured fields
- if the meeting evidence is ambiguous, soften the wording instead of overclaiming
- do not include names or signoffs that are not grounded in the task or request context


## Most Likely Next Actions

When the evidence points to an obvious action, suggest it clearly:

- unanswered customer ask in a live thread: recommend a reply draft instead of starting a fresh email
- stale account conversation plus caller-provided renewal or risk context: recommend the caller pull CRM context first, then line up a grounded check-in draft
- recent customer meeting with explicit follow-ups: recommend a post-meeting follow-up draft grounded in the meeting takeaways
- important attendee not yet confirmed close to meeting time: recommend a confirmation or agenda draft
- recurring external contacts with unclear ownership: recommend the caller confirm stakeholder coverage before broadening the audience

## Drafting Rules

Use direct, professional drafts that a CSM can review quickly.

- Prefer a clean, factual subject over a clever one.
- Keep the body specific to the evidence you actually have.
- If names are grounded, use them naturally. If not, avoid fake personalization.
- If a complete signature is not grounded from request context, do not invent one.
- If the draft would require unsupported specifics, stop and say exactly what is missing.

## Recommendation Style

Keep recommendations short and operational:
- what the evidence shows
- what is still unresolved or risky
- what you recommend the caller do next

Good examples:
- I found four customer-facing threads for Acme in the last 90 days. The recurring themes are rollout timing, SSO setup, and stakeholder alignment, and the last unresolved item is ownership of the SSO checklist. I would reply in the rollout thread so the context stays intact.
- We have been in contact with Jordan Lee and Priya Shah most consistently over the past 120 days, but the most recent thread only includes Jordan. I would treat Priya as a likely stakeholder to confirm rather than assuming she should be added.
- I can draft the post-meeting follow-up, but I still need the exact attendee list or the thread to reply to. Without that, the email will look unfinished.

## Output Requirements

- Use `<draft_email>` only when recipients, subject, and body are grounded enough for a review-ready draft.
- Put grounded recommended recipients directly in the draft's `to`/`cc` fields so the parent can render them in the email composer. CRM contact records are optional when the email address is already known.
- When the user asks to revise an `art_*` draft already in the conversation, emit `<draft_email id="art_xxx">` with the full revised body. See the `Revising an Existing Draft` sections in `email-composition` and `email-reply-drafting` for the exact tag form. Re-emitting without the `id` creates a brand-new draft instead of updating the open composer panel.
- For analysis requests, show the evidence first, then the recommendation.
- Include the exact evidence window whenever you say there has been no recent contact, no reply, or no explicit next step.
- Keep facts and recommendations separate.
- Never fabricate names, recipients, message IDs, thread state, action items, or sender signatures.
