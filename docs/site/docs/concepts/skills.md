# Skills & Playbooks

Skills are **curated operational playbooks** that teach agents how to handle specific workflows. They define procedures, routing rules, tool contracts, and output formats — giving agents domain expertise beyond their base system prompt.

Skills are not tools. Tools execute actions; skills teach agents *how* to use their tools effectively.

## Progressive disclosure

Skills use a three-level disclosure model to keep system prompts lean:

| Level | When | What the agent sees |
|---|---|---|
| **Level 1** | Always (system prompt) | Skill name + description — just enough for the agent to know the skill exists |
| **Level 2** | On activation | Full playbook body — detailed procedures, routing rules, output contracts |
| **Level 3** | On demand | Support files (reference tables, data shapes, examples) within the skill directory |

This means agents don't pay the token cost of every playbook on every request — they load the full playbook only when the user's request matches a skill's description.

## Built-in skills

| Skill | Agent | What it teaches |
|---|---|---|
| `customer-communications-playbook` | MainAgent | Cross-agent coordination for customer outreach — when to delegate to RecordsAgent, EmailsAgent, or MeetingsAgent |
| `meetings-agent-playbook` | MeetingsAgent | Meeting research, prep, transcript analysis, invite coverage, scheduling boundaries |
| `emails-agent-playbook` | EmailsAgent | Email search, drafting, reply handling, thread context |
| `records-agent-playbook` | RecordsAgent | CRM queries, record resolution, warehouse data shapes |
| `research-agent-playbook` | ResearchAgent | Web search, company news, SEC filings, research workflows |
| `tasks-agent-playbook` | TasksAgent | Task creation, scheduled tasks, follow-up management |
| `email-composition` | Cross-agent | Email drafting patterns and output formatting |
| `email-reply-drafting` | Cross-agent | Reply-specific drafting rules |
| `application-context` | MainAgent | Product vocabulary, navigation areas, CSM workflow terminology |

## Discovering skills

### SDK

```python
import agentflow as af

af.Client(endpoint="https://your-instance.agentflow.ai")

# List all discovered skills
skills = await af.Skill.list()
for skill in skills:
    print(f"{skill.name}: {skill.description[:80]}...")

# Get a specific skill with its full playbook
skill = await af.Skill.get("meetings-agent-playbook")
print(skill.body)

# List skills assigned to a specific agent
agent = await af.Agent.get("MainAgent")
agent_skills = await af.Skill.list_for_agent(agent.id)

# Or via the agent directly
agent_skills = await agent.list_skills()

# Load a support file within a skill
content = await skill.get_content(file_path="references/warehouse-response-shapes.md")
```

### REST API

```bash
# List all skills
GET /skills

# Get a skill by name (includes full playbook body)
GET /skills/{name}

# Get skill content (main playbook or support file)
GET /skills/{name}/content?file_path=references/data-shapes.md

# List skills for a specific agent
GET /agent/{agent_id}/skills
```

## Skill structure

Skills are defined as directories containing a `SKILL.md` file with YAML frontmatter:

```
skills/
  meetings-agent-playbook/
    SKILL.md                          # Main playbook
    references/
      warehouse-response-shapes.md    # Support file
  customer-communications-playbook/
    SKILL.md
```

### SKILL.md format

```markdown
---
name: meetings-agent-playbook
description: Use this skill for customer meeting support in CSM workflows. Activate whenever the task involves checking recent or upcoming meetings, validating invite coverage, proposing open time blocks, or using meeting transcripts for prep and follow-up.
agents:
  - MeetingsAgent
---

# Meetings Agent Playbook

Your goal is to do the legwork for customer meeting research and prep...

## Mission
...

## Working Boundaries
...

## Tool Contracts
...
```

### Frontmatter fields

| Field | Required | Description |
|---|---|---|
| `name` | Yes | Unique identifier (lowercase, hyphens, must match directory name) |
| `description` | Yes | When to activate this skill — the agent matches user requests against this |
| `agents` | No | List of agent names this skill applies to (empty = all agents) |
| `metadata` | No | Arbitrary key-value metadata |

## How agents use skills

1. At startup, all skills are discovered from `SKILL.md` files
2. The `available_skills` prompt block injects a compact catalog (name + description) into each agent's system prompt
3. When a user request matches a skill's description, the agent activates it via the `load_skill` tool
4. The full playbook body is loaded and the agent follows its procedures
5. If the playbook references support files, the agent can load them on demand

This means the agent's base prompt stays small (just the skill catalog), but the full operational knowledge is available when needed.