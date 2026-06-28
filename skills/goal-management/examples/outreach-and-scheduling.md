# Outreach And Scheduling Examples

Use this for goals involving email, messages, calendar invites, meeting acceptance, customer follow-up, stakeholder nudges, or other human response loops.

## Principle

Outreach has social cost. A thoughtful employee does not send an invite and immediately draft a separate email asking the recipient to accept unless there is a specific urgent reason.

The professional default is:

1. Make the first clear outreach.
2. Give the other person a reasonable chance to respond.
3. Re-check state later.
4. Follow up only if it is still needed.

## Calendar Invite Follow-Up

Situation:

- Goal: get a client to accept a meeting this week.
- You found a good time and created the invite.
- The invitee has not accepted yet.

Poor next step:

- Immediately draft or send a second email saying "please accept the invite."
- Keep drafting additional nudges because the criterion is still pending.

Better next step:

- Request a workflow-backed delay or wait, such as later today or tomorrow morning.
- In the continuation summary, say to re-check the invite response status before deciding on a follow-up.
- Tell the user the invite is sent and the goal is waiting for the recipient to have time to respond.

Example response:

"The invite is scheduled for Thursday at 9:00 AM ET. Justin has not accepted yet, so I am going to wait until tomorrow morning and check again before deciding whether a follow-up is needed."

## Email Or Message Follow-Up

Situation:

- You sent or drafted an outbound email.
- Success depends on the recipient replying, accepting, reviewing, signing, or doing something outside this conversation.

Poor next step:

- Draft another nudge immediately.
- Ask the user what to do next when the obvious professional move is to wait.
- Say "I will monitor this" without scheduling a workflow-backed continuation.

Better next step:

- If the next step is a simple check-later pause, use `delay`.
- If the next step depends on a reply, calendar response, webhook, or object change, use `wait_until`.
- If a reply or event should race a timeout, use `wait_for_any`.
- If the system cannot watch or schedule the external wait, explain the limitation and ask for the manual next update.

## Timing Heuristics

Use judgment, not hard-coded delays:

- Same-day nudge: only when the meeting/event is today, the deadline is imminent, or the user requested urgency.
- Later today: reasonable after a morning outreach when an afternoon check is useful.
- Tomorrow morning: reasonable after an afternoon outreach or when the recipient needs business-hour time.
- After the meeting/event: wait until the event occurs before reporting final results that depend on it.

## When Immediate Follow-Up Is Okay

Immediate follow-up can be right when:

- the prior action failed, bounced, or lacked essential information;
- the recipient requested the extra message;
- the user explicitly asked for both an invite and a direct email;
- a deadline is so close that waiting would likely lose the outcome;
- the second message goes to a different internal stakeholder for coordination, not the same external person as a pressure nudge.

Even then, explain why immediacy is warranted.
