import type { WorkspaceContext } from './workspace-scope.ts';
import { createSdkChatRepository as createChat } from '@es-agentflow/acorn-ui-agentflow/conversation';
import { createAutomationTransport } from './automation-transport.ts';
import type { WorkspaceSession } from './core-session.ts';

export {
  retireSdkChatSession,
  chatHistory,
  projectSavedConversationTimeline,
  projectExperimentTimeline,
} from '@es-agentflow/acorn-ui-agentflow/conversation';

export function createSdkChatRepository(
  options: Parameters<typeof createChat>[0] & { client: WorkspaceSession; context?: WorkspaceContext },
) {
  const repository = createChat(options);
  return Object.assign(repository, {
    automation: createAutomationTransport(options.client, options.context?.path ?? null, options.fetch),
  });
}
