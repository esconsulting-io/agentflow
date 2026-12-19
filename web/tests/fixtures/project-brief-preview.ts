import type { ChatRepository } from '@esconsulting-io/acorn-ui-agentflow';
import { projectBriefType } from '../../src/artifacts/project-brief/definition';

export const projectBriefSample = {
  title: 'ES App Launch', summary: 'Launch a tenant-bound AgentFlow website with a Vue artifact owned by the app.',
  milestones: [
    { name: 'App boots', status: 'done' },
    { name: 'Custom Vue artifact', status: 'active' },
    { name: 'Review release', status: 'planned' },
  ],
};
const agent = { id: 'local-preview-agent', name: 'Local sample' };
const conversation = { id: 'local-artifact-preview', title: 'Project brief · local sample',
  agentId: agent.id, agentName: agent.name, canSend: false, active: false };

export const projectBriefPreview: ChatRepository = {
  key: 'project-brief-local-preview',
  async list() { return { agent, conversations: [conversation], nextCursor: null }; },
  async load(id) {
    if (id !== conversation.id) throw new Error('Unknown sample conversation.');
    return { conversation, entries: [{ id: 'sample-response', kind: 'assistant', status: 'completed',
      name: agent.name, text: 'Local sample: open the project brief to try its app-owned Vue renderer.',
      artifacts: [{ id: 'local-project-brief', type: projectBriefType, title: projectBriefSample.title, state: 'ready' },
        { id: 'local-markdown', type: 'markdown', title: 'Default renderer sample', state: 'ready' },
        { id: 'invalid-project-brief', type: projectBriefType, title: 'Invalid brief sample', state: 'ready' }] }] };
  },
  async artifact(conversationId, id) {
    if (conversationId !== conversation.id) throw new Error('Unknown sample conversation.');
    if (id === 'local-project-brief') return { id, type: projectBriefType, title: projectBriefSample.title, content: projectBriefSample, generating: false };
    if (id === 'invalid-project-brief') return { id, type: projectBriefType, title: 'Invalid brief sample', content: { title: '' }, generating: false };
    if (id === 'local-markdown') return { id, type: 'markdown', title: 'Default renderer sample', content: '# Default renderer\n\nUnregistered types keep the existing Acorn renderer.', generating: false };
    throw new Error('Unknown sample artifact.');
  },
  async send() { throw new Error('The local sample is read-only.'); },
  retire() {},
};
