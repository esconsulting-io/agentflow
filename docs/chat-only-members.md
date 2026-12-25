# Chat-only members

`AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS` limits the members of chosen tenants to chatting. Use it when a login is shared or
public, so that whoever holds its token cannot change the workspace, run up other costs or make the server call an
address they picked. It is unset by default and restricts no tenant.

## Turn it on

Set the exact tenant names, comma-separated, on **both** the API and the worker processes, then restart them:

```bash
AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS=tenant_a,tenant_b
```

A malformed or repeated name stops startup. It needs no extension and no migration, no API can change it, and removing
it restores the normal permissions. Every other tenant of the deployment behaves as before.

Check it with a member's token: `PATCH /api/v1/settings` answers 403 with code `chat_only_member` and the message
"This account can only chat in this workspace."

## Who it limits

Every user of a listed tenant whose token does not carry tenant-admin authority (`agentflow:admin`). Tenant admins and
machine tokens keep their permissions. Work that runs in the background without an admin's token, such as a background
tool job an admin started, is treated as a member's.

## What a limited member can do

- **Routes.** Only those listed in `agentflow_core/app/chat_only_access.py`: chat, their own conversations, attachments, answering
  questions and approvals, and reading what the chat screen shows. Everything else answers 403 `chat_only_member`, including routes of
  extensions and routes added later.
- **Tools.** Bundled tools listed in `agentflow_core/tools/chat_only.py`, which stay inside the conversation. Other bundled
  tools and all extension tools are neither offered to the model nor run; that includes web search, page fetching,
  memory, wiki and settings changes, goals and file export. Custom, toolkit and MCP tools run on the agents an admin
  assigned them to, so assign only tools that are safe for anyone holding the login.
- **Callbacks.** A chat request with a callback address is refused.
- **Uploads.** Each file is limited to `AGENTFLOW_CHAT_ONLY_MAX_UPLOAD_BYTES` (default 10 MiB), and each user to
  `AGENTFLOW_CHAT_ONLY_MAX_UPLOADS` stored attachments (default 200). A shared login shares that count; deleting
  attachments frees it.

## What it does not do

- It does not limit spend: set a budget. Members can choose any model the tenant has enabled.
- It does not separate people who share one login. They see, rename and delete each other's conversations and
  attachments, and can cancel each other's runs.
- It does not undo earlier changes. Agents, tools and goals a member created before the tenant was listed still exist.

## Adding a route or a tool

Add a route to `CHAT_ONLY_ROUTES` or a tool to `CHAT_ONLY_SYSTEM_TOOLS` only if chatting needs it, it changes nothing
outside the caller's conversations, and it never calls an address taken from the request.
