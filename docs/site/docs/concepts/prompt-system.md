# Prompt System

AgentFlow uses a **modular prompt system** where agent behavior is assembled from composable **prompt blocks**. Instead of writing monolithic system prompts, you choose an ordered list of block IDs and optionally append per-agent `custom_instructions`.

## How it works

Every agent's system prompt is built from an ordered list of blocks. Each block is an independent unit — a set of instructions for a specific concern (personality, tool usage, artifact formatting, error handling, etc.). Users can:

- Choose which built-in blocks are active
- Reorder those blocks
- Preview the assembled prompt before saving
- Add one freeform `custom_instructions` string at the end of the static prompt

## Block categories

| Category | Blocks | What they control |
|---|---|---|
| **Core** | `soul`, `role`, `constitution`, `communication`, `instructions`, `answer_format` | Agent identity, personality, communication style, response format |
| **Capabilities** | `tool_guidance`, `error_handling`, `cached_results`, `sub_agent_context` | How the agent uses tools, handles errors, leverages cached data |
| **Artifacts** | `artifact_draft_email`, `artifact_draft_meeting_invite`, `artifact_draft_task`, `artifact_draft_slack_message` | Output formatting for structured artifacts |
| **Dynamic** | `datetime`, `available_skills` | Injected at request time — current timestamp and skill catalog |

Different agents have different default block lists. `MainAgent` includes artifact blocks and skill awareness; `EmailsAgent` only includes email-specific artifact blocks; `ResearchAgent` has no artifact blocks at all.

## Per-user prompt configuration

Users can customize which built-in blocks are active for any agent, saving an ordered `block_ids` list plus optional `custom_instructions` via the API. This enables power users to tune agent behavior without modifying the underlying agent code.

### SDK

```python
agent = await af.Agent.get("MainAgent")

# List available blocks
blocks = await agent.get_prompt_blocks()
for block in blocks:
    print(f"[{block['category']}] {block['id']}: {block['name']}")

# Get current configuration
config = await agent.get_prompt_config()
print(f"Active blocks: {config['block_ids']}")

# Save a custom configuration
await agent.save_prompt_config(
    block_ids=["soul", "role", "communication", "tool_guidance", "error_handling"],
    custom_instructions="Always respond in bullet points. Focus on actionable insights.",
)

# Preview the assembled prompt (without saving)
preview = await agent.preview_prompt(
    block_ids=["soul", "role", "communication", "tool_guidance"],
    custom_instructions="Be concise.",
)
print(f"Token count: {preview['estimated_tokens']}")
print(f"Prompt: {preview['full_prompt'][:500]}...")

# Reset to agent defaults
await agent.reset_prompt_config()
```

### REST API

```bash
# List available blocks for an agent
GET /agent/{agent_id}/prompts/blocks

# Get block details (content, type, category)
GET /agent/{agent_id}/prompts/blocks/{block_id}

# Get current prompt configuration
GET /agent/{agent_id}/prompts/config

# Save prompt configuration
POST /agent/{agent_id}/prompts/config
{
  "block_ids": ["soul", "role", "communication", "tool_guidance"],
  "custom_instructions": "Always respond in bullet points."
}

# Update prompt configuration
PUT /agent/{agent_id}/prompts/config

# Reset to defaults
DELETE /agent/{agent_id}/prompts/config

# Preview assembled prompt
POST /agent/{agent_id}/prompts/preview

# Preview outbound LLM messages with dynamic context (KB results, attachments)
POST /agent/{agent_id}/prompts/full-preview

# Validate a configuration
POST /agent/{agent_id}/prompts/validate

# Analyze static vs dynamic content
POST /agent/{agent_id}/prompts/analyze
```

All prompt endpoints also have sub-agent variants at `/agent/{id}/subagents/{sub_id}/prompts/*`.

## Block types

### Static blocks

Static blocks contain fixed text — agent personality, communication rules, formatting instructions. Their content is defined at the framework level and doesn't change between requests.

### Dynamic blocks

Dynamic blocks generate content at request time:

- **`datetime`** — injects the current date and time for temporal awareness
- **`available_skills`** — injects the skill catalog (name + description for each available skill)

## Custom instructions

If built-in blocks are not enough, add one per-agent `custom_instructions` string:

```python
await agent.save_prompt_config(
    block_ids=["soul", "role", "communication", "tool_guidance"],
    custom_instructions="Communicate in a formal, executive-briefing style.",
)
```