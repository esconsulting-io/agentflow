# Conversation

The `Conversation` class provides access to conversation history, message management, and title operations.

## Listing conversations

```python
# All conversations
conversations = await af.Conversation.list()

# Filter by agent
conversations = await af.Conversation.list(agent_id=agent.id, limit=20)

for conv in conversations:
    print(f"{conv.title or 'Untitled'} — {conv.message_count} messages")
```

## Retrieving a conversation

```python
conv = await af.Conversation.get("conv_abc123")

# Access messages
for msg in conv.messages:
    print(f"[{msg.role}] {msg.content[:100]}...")

# Access metadata
print(f"Title: {conv.title}")
print(f"Agent: {conv.agent_id}")
print(f"Messages: {conv.message_count}")
```

## Title management

```python
# Auto-generate a title from conversation content
title = await conv.generate_title()

# Set a custom title
await conv.set_title("Q3 Revenue Analysis")
```

## Refreshing data

```python
# Reload conversation from the server
await conv.refresh()
```

## Deleting conversations

```python
# Via class method
await af.Conversation.delete("conv_abc123")
```

## Message dataclass

| Field | Type | Description |
|---|---|---|
| `id` | `str` | Message ID |
| `role` | `str` | `"user"`, `"assistant"`, or `"system"` |
| `content` | `str` | Message text content |
| `created_at` | `datetime | None` | When the message was created |
| `metadata` | `dict` | Additional message metadata |