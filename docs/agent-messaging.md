# Agent conversations

`message_agent(recipient=..., message=...)` sends ordinary asynchronous input.
Parent and child agents use the same turn loop and conversation history. A message
is accepted once; an acknowledgement means saved, not answered.

For a task recipient, `blocking=true` waits for the receiving child's actual
reply and returns it as this tool's result. The default remains asynchronous.
Both modes admit the same ordinary input: no extra background tool job, waiting
instruction, reply handshake or corrective prompt is created. The accepting
turn owns the reply; a synchronous reply does not also wake the parent later.
Parent and conversation recipients retain their asynchronous update contract.

- A working agent reads new input at its next safe boundary, including the check
  before it finishes. A message does not force it to stop, reply, or take an extra
  turn. Its normal response and tool decisions determine what happens next.
- An idle child starts another ordinary turn with its retained history. Explicit
  new input can also resume a failed attempt; this does not automatically retry
  failed work. A stopped child cannot resume.
- A child's normal reply goes to its parent, including a clarification question,
  just as a root agent's reply goes to the user. The parent's answer resumes the
  same child conversation. No separate message or waiting acknowledgement is
  needed. Asynchronous updates during ongoing work use `message_agent`.

Use `recipient={type: parent}` from a delegated child, or
`recipient={type: task, task_id: ...}` from its parent. Keep the original task ID
for subsequent messages, progress and Stop. Two messages arriving at an idle child
are admitted atomically: one schedules the next turn and the other joins its
incoming input. Both remain in history, without duplicate worker executions.
The final input check and intake closure share the admission lock. A message that
arrives during worker teardown starts the next turn rather than being stranded
in the finished turn; result and diagnostic persistence keep their existing lifecycle.
Conversation recipients use `recipient={type: conversation, conversation_id: ...}`
and retain their existing access checks and scheduling.

The parent, sender and recipient must retain their existing tenant, user,
conversation and execution-scope authority. Durable workers and outbox jobs own
recovery; wake budgets bound automatic exchanges. These safeguards do not define
a second conversational policy for children.

## Timeline and execution

The original child card contains its original input followed by child replies and
parent messages in sequence order. Later attempts update that same card. Model
settings remain in Input. Historical wait arguments never produce a persistent
“Waiting for reply” badge. The actual current execution supplies running, success,
failed or stopped state; raw attempts remain available in diagnostics.

Completion notifications are internal conversation input, not additional status chips.
The original execution card owns the visible status and transcript. They do not instruct the parent
to repeat a user-facing answer. A root turn that has already consumed a receipt
prevents the durable wake job from starting another turn for that same receipt.
Direct background results and their input receipts publish in one transaction,
including stale-worker recovery. Delaying delivery cannot create fresh input
after a parent has already read that result and answered. A pending completion
receipt does not supersede the human input when deliberately retrying a failed
turn; a newer human message or an admitted parent turn still does.

Unchanged system-agent convergence retains the configuration timestamp. A cold
worker therefore cannot invalidate a parent's authorization snapshot by saving
the same definition. Actual configuration changes and revocations still reject
stale dispatch.

Tools that publish or consume conversation rows outside the executor's reserved
sequence range report those sequences through its existing runtime sink. Later
output adopts a fresh owned range, so an asynchronous message cannot appear after
the answer written in response to it. This is sequence ownership, not reply polling.

## Retired reply-wait protocol

New messaging calls have no `mode`, `timeout_seconds` or `continue_after_reply`
arguments. Invalid or retired arguments fail validation; they are not silently
ignored. Historical tool names remain direct-only asynchronous entry points, not
separate runtime paths. Persisted transcript rows and checkpoint fields from older
workers stay readable for recovery, without granting new reply-specific turns.

## Regression boundaries

Worker/provider integration coverage protects same-named writer isolation,
working-child updates during a provider call, asynchronous child questions,
multiple feedback rounds, simultaneous idle messages, failure notices and explicit
recovery, cancellation, approval, rollback and scoped history. Sequence tests
protect parallel siblings and fresh reply blocks. Timeline tests protect one card,
ordered messages, current status and reload projection. UI coverage rejects the
historical stale waiting badge. Retired wait-handshake tests are consolidated into
these ordinary conversation flows.
