import type { Agent } from './responses/agents.ts';

export function findResourceAuthor(agents: readonly Agent[]) {
  return agents.find(agent => agent.name === 'ResourceAuthorAgent' && agent.source === 'system'
    && agent.available && agent.can_be_chat_root);
}
