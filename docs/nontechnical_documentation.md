# Understanding AgentFlow

This document explains AgentFlow in plain language — the vocabulary, user-visible behavior, and common workflows. It is organized around common questions: what agents, tools, mentions, and artifacts are; how you use an agent; and what guardrails control. 

## 1. What is AgentFlow?

### What problem does AgentFlow solve?

Most AI assistants center on the model — which provider, which version, which prompt. In day-to-day use, the model is only part of the answer. What makes an agent reliable day to day is everything around it: tools that reach your systems, memory across turns, routing to the right specialist, approvals before sensitive actions, and guardrails that catch unsafe or off-topic input.

AgentFlow is the system that wraps the model and makes it usable: connecting to your tools, remembering prior turns, sending work to the right specialist, asking for approval before sensitive actions, and applying guardrails when input is unsafe or off-topic.

Instead of one general-purpose chatbot that tries to do everything itself, AgentFlow works like a small team. There are specialists for email, tasks, meetings, research, CRM records, and more. When you send a request, a **main agent** receives it first — that is the agent you are chatting with in the UI. Its job is to figure out who should handle the work and pass the request along. It does not try to guess its way through unfamiliar tasks. If no specialist or tool can help, it says so rather than making something up.

### How does an agent turn a request into a result?

Every user request follows the same high-level loop:

1. **You send a message** — typed in chat, passed through an API, or triggered by a button or automation.
2. **The main agent reads your request** — together with conversation history, attached files, @-mentions, and any knowledge bases in scope for this turn.
3. **The main agent decides what to do** — answer directly, use a tool (search CRM, draft an email, run a query), or hand the work to a specialist.
4. **Work runs** — tools and specialists may run one after another. A request like "draft a follow-up email and create a task for next week" can go to the email specialist first, then the tasks specialist, without you managing that handoff.
5. **Results come back** — text appears in the chat as it is generated. When the work produces something structured — a report, task list, or query result — it may also show up as an **artifact** in the panel beside the conversation.

You see one conversation. Behind the scenes, AgentFlow keeps a record of every handoff, tool use, and result so the run can be reviewed, cancelled, or retried without losing state.

### What is a conversation?

A **conversation** is the persistent thread that holds everything from a working session with an agent: your messages, the agent's replies, tool activity, and any artifacts produced along the way.

Every time you send a request to an agent — whether you open a new chat, send a follow-up in an existing thread, or trigger a run from an API or button — that work is tied to a conversation. A **new chat** starts a fresh conversation with no prior context. A **follow-up in the same thread** continues the same conversation, so the agent can refer to what you discussed earlier.

Conversations are durable. You can leave and come back, search past sessions, or regenerate a reply from an earlier point without starting over. That persistence is what makes multi-step work — research today, draft tomorrow, send after approval — practical over time.

---

## 2. Core concepts

### What is an agent?

An **agent** is an AI assistant set up for a particular job — with its own instructions, tools, and knowledge. Usually you talk to one **main agent**, which is the front door for your requests. Other agents exist as specialists the main agent can bring in when the work fits their domain.

### What is a sub-agent?

A **sub-agent** is a specialist agent the main agent hands work to — for example, one focused on email, tasks, research, or CRM records. The handoff happens behind the scenes: you stay in the same chat, and the main agent decides when to bring a specialist in and weaves the result back into your conversation.

### What is a tool?

A **tool** is an action the agent can take in your systems: search CRM records, draft an email, check a calendar, run an analytics query, and so on. Without tools, the agent can only respond from what is already in the conversation. With tools, it can look up live data and take real steps on your behalf — usually after you ask, and sometimes only after you approve.

### What are skills and knowledge bases?

**Skills** are playbooks the agent can load when a task needs a specific workflow — for example, how to draft a customer email or prepare a quarterly report. **Knowledge bases** are searchable document collections — policies, product docs, internal playbooks, uploaded files — the agent can retrieve from during a turn. In short: tools let the agent *do* things, skills teach *how* to do them well, and knowledge bases supply the reference material to draw on.

### What is an MCP server?

**MCP** (Model Context Protocol) is how tools from outside apps get connected to AgentFlow. Built-in tools — search CRM, create a task, draft an email — ship with the system. MCP is the setup path for everything else: an admin links an app your company already uses (project tracker, wiki, dashboard), signs in on behalf of the workspace, and that app's actions become available to the agent. After that, you ask for outcomes the same way — look up open tickets, add a note to a shared doc — with the same chat, approvals, and conversation history as any built-in tool. You never configure MCP in a message; an administrator sets up the connection once for the workspace.

### What are mentions?

**Mentions** are `@` references in chat that point at a specific record — an account, contact, opportunity, meeting, email thread, or Slack channel. They pull that item's context into the conversation so the agent works from the record you meant, not a guess based on a similar name.

### What are artifacts?

An **artifact** is a structured deliverable the agent creates when chat text alone is not enough — a report you might edit section by section, a task table you can update in place, a query result with sortable columns, or an interactive canvas. Chat is for the back-and-forth; artifacts are for the thing you keep, share, or act on. They appear next to the conversation so you can work with the output directly instead of scrolling through a long reply or copying it somewhere else.

---

## 3. How you use an agent

There are three common ways to start or continue agent work. All of them use the same underlying system; what differs is what triggers the run and whether you type the message yourself.

1. **Chat** — you open a conversation and type a message in a chat UI.
2. **API** — another application sends a message on your behalf through AgentFlow's chat API, often to automate a workflow or connect a custom interface.
3. **Button or automation** — a UI button, scheduled job, or follow-up from an artifact sends a prefilled or hidden message that starts a run without you typing it word for word.

### Does every request belong to a conversation?

Every run is tied to a **conversation** — see [What is a conversation?](#what-is-a-conversation) above. That does not always mean a brand-new thread. Opening a new chat starts a fresh conversation with no prior context. Sending another message in an existing thread, calling the API with the same conversation reference, or triggering an automation attached to an ongoing session continues the conversation you already have. Each request creates or extends a record of the work — not necessarily a blank slate.

### Other entry points worth knowing

The same agent runtime also handles messages from **Slack threads** (when Slack is connected for your workspace), **scheduled jobs** that run on a timer, and **artifact follow-ups** where an action you take on an artifact — updating a task, approving a step — prompts the agent to pick up where things left off. These are still conversations; they just begin from somewhere other than the main chat box.

---

## 4. Safety and control

### What is a guardrail?

A **guardrail** is an automatic check on what goes into or comes out of a conversation. Before or during a run, AgentFlow can evaluate a message against policies your organization configures — for example, blocking unsafe or manipulative requests, flagging sensitive personal information, or declining clearly off-topic input. When a guardrail triggers, the agent may stop and show a standard response instead of proceeding. Administrators can enable policies and choose which model runs the check; the goal is consistent boundaries, not case-by-case judgment by the agent itself.

### When does the agent ask for approval?

Some tools can have real-world impact — sending an email, placing a phone call, posting to an external system — so they require **approval** before they run. When the agent wants to use one of these tools, it prepares the action and waits for you to confirm or reject it. You stay in control of consequential steps; the agent can draft and recommend, but it does not silently execute high-impact actions unless your configuration explicitly allows it.

### Who can see what?

AgentFlow is built for multi-tenant use: each organization's data, agents, conversations, and settings are isolated from others. Within your organization, access still matters. Knowledge bases can be private to their creator, shared as public inside the workspace, or visible to administrators. If you lack permission to view something, you cannot open it — and the system will not tell you who owns it or confirm that it exists. That protects private work from being discovered by guesswork. Tools and agents also respect the credentials and permissions of the signed-in user, so the agent can only reach systems and records you already have access to.

---

## Further reading

For technical detail — architecture, API reference, SDK usage, and deployment — see the [AgentFlow documentation](https://docs.useagentflow.co/introduction).
