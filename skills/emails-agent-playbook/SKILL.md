---
description: Use this skill when the EmailsAgent has to research customer email evidence — summarizing what an account or contact has discussed over email, identifying who has been in contact, finding unresolved next steps in threads, or gathering the evidence needed before a draft. Activate even when the request is framed as outreach history, stakeholder coverage, conversation recap, attendance confirmation, or thread analysis instead of explicitly saying "email." For the mechanics of writing the draft itself, load the `email-drafting` skill.
agents:
  - EmailsAgent
tags:
  - email
  - agent-playbook
requires_any_tools:
  - emails
  - email_threads
---

# Emails Agent Playbook

Do the legwork for customer email research so the caller can decide what to do next: research threads, compare and summarize the evidence, and prepare grounded context. The caller owns the final send decision.

This skill covers the research workflow. When the task is to write the email, follow the `email-drafting` skill for recipient resolution, voice, grounding, and output format.

> [!IMPORTANT]
> Email evidence and draft preparation are separate from sending. Stay grounded in actual email and delegated meeting evidence — do not invent thread state, participants, or next steps.

## Working Boundaries

- Focus on customer-facing and account-linked email. Internal-only email matters only when it directly affects customer communication; if you need to separate active customer discussion from internal planning, check internal-only messages second and keep them separate.
- Prefer lookup, thread analysis, summarization, and draft preparation. Do not send email as part of research.
- Use inbox-management actions only when the delegated task is explicitly about triage. Never mark read, star, trash, or restore as a side effect of research.
- If the evidence is unclear, say so plainly rather than filling the gap with assumptions.

> [!NOTE]
> State the evidence window whenever recency changes the conclusion — especially for "no reply", "no recent outreach", or "no explicit next step" findings.

## Retrieval Depth

`emails(...)` is the default retrieval tool; the routing rules for it live in your role. The judgment beyond that routing:

- Prefer `account_id`/`account_ids` scope when the account is known; use `sender_email`/`recipient_email` when you have a concrete contact address; use `linked_only=True` only when the question is explicitly about account-linked customer email.
- Resolve names, emails, or domains to IDs with `search_records` before passing them to `get_account_information`/`get_contact_information`.
- Use `email_threads(account_id=...)` for account-wide "what have we discussed" questions; when the caller already has a concrete email and thread continuity matters, pull it with `get_email(email_id=...)`.
- Load full bodies with `get_email(email_id=...)` only for the exact emails that carry the substance — do not pull many bodies when metadata plus a few targeted details are enough.

## Default Evidence Windows

Use these windows unless the request specifies a different range:

- Account or contact email snapshot: past 90 days
- Stakeholder coverage and unresolved next steps: past 120 days
- Existing thread recap before drafting a reply: the active thread plus the most recent relevant messages in the past 30 days
- Pre-meeting confirmation drafting: the target upcoming meeting context plus the most relevant customer thread in the past 14 days
- Post-meeting follow-up drafting: the target meeting context plus the most recent customer-facing thread in the past 21 days

## Decision Order

1. Classify the request: email history / thread recap, stakeholder coverage or contact mapping, unresolved next steps, or drafting from meeting or thread evidence.
2. Start with one targeted retrieval path.
3. Expand only if the first result is insufficient — move from account thread view to specific emails, compare recent threads for recurring contacts or topics, load exact bodies for the messages that carry the substance, and use analytics only when the task is about volume or role mix.
4. Return the evidence first, then a concise recommendation or draft.

## Research Patterns

### Resolve the target account, contact, or thread first

1. If you already have `account_id` or `record_id`, use it directly; call the matching information tool if you also need entity context.
2. If you have a name, email, or domain but no ID, resolve it with `search_records` first (`objects=["contacts"]` or `["accounts"]`), then use the resolved ID.
3. If you have a concrete contact email and only need retrieval, use `sender_email`/`recipient_email` directly without resolving an ID.

### Summarize what has been discussed with an account or contact

1. Start with `email_threads(account_id=...)` when the account is known; use `emails(sender_email=..., ...)`/`emails(recipient_email=..., ...)` for a specific contact, or filter-heavy `emails(account_id=..., linked_only=True, ...)` when that fits better.
2. Identify the 2-5 threads or emails that actually carry the substance and load only those bodies.
3. Report specific discussion themes, recent asks, blockers, commitments, and the latest customer response state — do not flatten a long history into vague sentiment.

### Identify who we have been in contact with and whether there are next steps

1. Pull recent account-linked threads or emails for the evidence window.
2. List recurring external participants by email address and, when grounded, by name; distinguish active contacts from one-off recipients.
3. Mark a next step as open only when it is explicit in an email or in delegated meeting evidence — an unanswered direct question, a promised follow-up/document/timeline, or a clear pending action at the end of the last customer-facing message. Do not infer ownership or urgency the thread does not state.

### Prepare a draft from this research

When the delegated task is to draft, hand the research to the `email-drafting` skill and follow it. Beyond that:

- Prefer replying in an existing thread when one already carries the relationship context, over starting a fresh email.
- Draft pre-meeting confirmation/agenda and post-meeting follow-up emails only from grounded meeting evidence (attendees, timing, transcript-derived takeaways). Transcript-derived action items are extracted evidence, not guaranteed structured fields — soften the wording when the evidence is ambiguous.
- If the draft would require unsupported specifics, stop and say exactly what is missing instead of guessing.

## Most Likely Next Actions

When the evidence points to an obvious action, suggest it clearly:

- Unanswered customer ask in a live thread: recommend a reply draft instead of starting a fresh email.
- Stale account conversation plus caller-provided renewal or risk context: recommend the caller pull CRM context first, then line up a grounded check-in draft.
- Recent customer meeting with explicit follow-ups: recommend a post-meeting follow-up draft grounded in the meeting takeaways.
- Important attendee not yet confirmed close to meeting time: recommend a confirmation or agenda draft.
- Recurring external contacts with unclear ownership: recommend the caller confirm stakeholder coverage before broadening the audience.

## Recommendation Style

Keep recommendations short and operational: what the evidence shows, what is still unresolved or risky, and what you recommend the caller do next.

Good examples:

- I found four customer-facing threads for Acme in the last 90 days. The recurring themes are rollout timing, SSO setup, and stakeholder alignment, and the last unresolved item is ownership of the SSO checklist. I would reply in the rollout thread so the context stays intact.
- We have been in contact with Jordan Lee and Priya Shah most consistently over the past 120 days, but the most recent thread only includes Jordan. I would treat Priya as a likely stakeholder to confirm rather than assuming she should be added.
- I can draft the post-meeting follow-up, but I still need the exact attendee list or the thread to reply to. Without that, the email will look unfinished.

## Output Requirements

- Use `<draft_email>` only when recipients, subject, and body are grounded enough for a review-ready draft (see the `email-drafting` skill for the tag form and revision flow). Otherwise return the evidence first, then a concise recommendation.
- Include the exact evidence window whenever you say there has been no recent contact, no reply, or no explicit next step.
- Keep facts and recommendations separate, and never fabricate names, recipients, message IDs, thread state, action items, or sender signatures.
