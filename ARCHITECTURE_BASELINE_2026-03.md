# Agentflow Architecture Baseline

Date: 2026-03-10

This file captures the measured baseline used by the March 2026 architecture audit.

## Agent Prompt And Tool Metrics

| Agent | Prompt chars | Prompt tokens | Tool count | Tool schema chars | Tool schema tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| `MainAgent` | 19,572 | 4,537 | 36 | 29,908 | 6,321 |
| `SalesforceAgent` | 4,897 | 1,120 | 16 | 11,729 | 2,472 |
| `TasksAgent` | 4,002 | 995 | 13 | 11,698 | 2,547 |
| `MeetingsAgent` | 3,010 | 754 | 16 | 15,925 | 3,529 |
| `EmailsAgent` | 3,896 | 957 | 17 | 16,614 | 3,629 |
| `RecordsAgent` | 4,578 | 1,063 | 18 | 14,627 | 3,099 |
| `ResearchAgent` | 2,286 | 523 | 11 | 8,770 | 1,839 |

## Available Skills Blocks

| Agent | Skill count | Block chars | Block tokens |
| --- | ---: | ---: | ---: |
| `MainAgent` | 1 | 844 | 160 |
| `SalesforceAgent` | 1 | 558 | 117 |
| `EmailsAgent` | 1 | 795 | 155 |
| `MeetingsAgent` | 1 | 719 | 143 |
| `RecordsAgent` | 1 | 464 | 91 |

## Runtime Block Probe

Additional runtime-block probing found that not all prompt builders are pure metadata renderers:

- `available_skills` remained small and cheap across agents
- probing `SalesforceAgent` runtime blocks triggered live GraphQL auth failures and returned empty content for `salesforce_context` and `salesforce_defaults`

Baseline implication:

- prompt-preview and prompt-measurement paths can currently depend on external auth and service availability
- runtime prompt blocks should be audited separately from static prompt blocks because they are not all equivalent in cost or side effects

## Skill Bodies

| Skill | Target agents | Chars | Tokens |
| --- | --- | ---: | ---: |
| `customer-communications-playbook` | `MainAgent` | 10,913 | 2,244 |
| `emails-agent-playbook` | `EmailsAgent` | 12,857 | 2,631 |
| `example-skill` | `ExampleSkillTestAgent` | 592 | 121 |
| `meetings-agent-playbook` | `MeetingsAgent` | 8,399 | 1,721 |
| `records-agent-playbook` | `RecordsAgent` | 11,575 | 2,647 |
| `salesforce-agent-playbook` | `SalesforceAgent` | 7,426 | 1,653 |

## Tenant DB Snapshot

- tenant: `syncly`
- conversations: `118`
- active conversations: `118`
- total `conversation_parts`: `918`
- average parts per conversation: `7.78`
- p95 parts per conversation: `24.9`
- max parts per conversation: `62`
- conversations with more than `1000` parts: `0`

### Part Type Counts

| Part type | Count |
| --- | ---: |
| `agent` | 339 |
| `user` | 289 |
| `tool` | 246 |
| `sub_agent` | 44 |

### Async Batch Jobs

| Operation | Status | Count |
| --- | --- | ---: |
| `sub_agent_async` | `completed` | 9 |
| `tool_async` | `completed` | 2 |
| `sub_agent_async` | `queued` | 1 |

## Payload Size Snapshot

| Field | Average | P95 | Max |
| --- | ---: | ---: | ---: |
| `content` | 487 B | 1.94 KB | 15.4 KB |
| `output_data` | 1.04 KB | 4.85 KB | 91.2 KB |
| `enrichment_data` | 4.1 B | 4 B | 57 B |

## Notable Outliers

- largest conversation: `conv_1771359440836_2iub5camc` with `62` parts
- next largest conversation: `39` parts
- a likely test conversation, `update_test_conv`, is among the larger conversations at `32` parts
- largest `output_data` rows are tool outputs:
  - `meetings`: `91.2 KB`
  - `deep_research`: `57.3 KB`
  - `meetings`: `31.5 KB`
  - `get_transcript`: `28.8 KB`
- largest `content` row is an agent segment in `update_test_conv` at `15.4 KB`
- `enrichment_data` is effectively empty/default on almost all rows
- there is at least one stale queued async job: `sub_agent_call_background_handle_test`, status `queued`, created `2026-02-15`

## Baseline Interpretation

- The architecture already has meaningful prompt pressure before conversation history is added.
- `MainAgent` is the biggest context consumer by a wide margin.
- The available-skills catalog is cheap relative to the base prompt and tool schemas.
- Tool outputs are the dominant stored payload risk, not user turns.
- The replay truncation bug is latent right now because the current tenant has no conversations above 1,000 parts.
- The stale queued async job is concrete evidence that async durability semantics need cleanup.
