import {
  getSettingsApiV1SettingsGet, listAgentsApiV1AgentsGet, previewAgentPromptApiV1AgentsAgentIdPromptBlocksPreviewPost,
  listArtifactTypesApiV1ArtifactTypesGet, getArtifactTypeApiV1ArtifactTypesArtifactTypeIdGet,
  listAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGet, createArtifactTypeApiV1ArtifactTypesPost,
} from '@es-agentflow/sdk';
import type { WorkspaceSession } from '../../lib/core-session.ts';
import { scopedCoreSession } from '../../lib/scoped-core-session.ts';

export const projectBriefType = 'site_project_brief';
export interface ProjectBrief {
  title: string;
  summary: string;
  milestones: { name: string; status: 'planned' | 'active' | 'done' }[];
}

export function parseProjectBrief(value: unknown): ProjectBrief {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid project brief.');
  const input = value as Record<string, unknown>;
  if (typeof input.title !== 'string' || !input.title.trim() || typeof input.summary !== 'string' ||
      !Array.isArray(input.milestones) || !input.milestones.length || input.milestones.length > 20) throw new Error('Invalid project brief.');
  return { title: input.title, summary: input.summary, milestones: input.milestones.map(value => {
    if (!value || typeof value !== 'object' || typeof value.name !== 'string' || !value.name.trim() ||
        !['planned', 'active', 'done'].includes(value.status)) throw new Error('Invalid project milestone.');
    return { name: value.name, status: value.status as ProjectBrief['milestones'][number]['status'] };
  }) };
}

export const projectBriefDefinition = {
  name: projectBriefType, label: 'Project brief demo', icon: 'ui-card',
  description: 'A project brief rendered by a Vue component owned by this site.',
  supports_streaming: true, display_mode: 'panel' as const, default_status: 'Ready',
  body: `Use <${projectBriefType}> for a project brief when requested. Its body is JSON with exactly these fields:
{"title":"Project title","summary":"A short summary","milestones":[{"name":"Milestone name","status":"planned"}]}
Milestone status is one of planned, active, done. Include one to twenty milestones. Close the artifact with </${projectBriefType}>. Do not generate HTML or JavaScript. The site supplies the Vue renderer.`,
};

export const projectBriefPrompt = `Create a ${projectBriefType} artifact titled "ES App Launch". Summary: "Launch a tenant-bound AgentFlow website with a Vue artifact owned by the app." Include three milestones: "App boots" done, "Custom Vue artifact" active, "Review release" planned. Use exactly title, summary and milestones at the top level; each milestone must contain exactly name and status, with status planned, active or done. Use the artifact type, not HTML. Do not call external integrations.`;

async function mainAgent(session: WorkspaceSession, expectedTenant: string, send: typeof fetch) {
  const request = scopedCoreSession(session, null, send)(new AbortController().signal);
  const identity = (await getSettingsApiV1SettingsGet(request())).data;
  if (!expectedTenant || identity.tenant_name !== expectedTenant) throw new Error('The site tenant identity changed.');
  const agents = (await listAgentsApiV1AgentsGet(request())).data;
  const agent = agents.find(value => value.name === 'MainAgent');
  if (!agent?.id) throw new Error('The main chat agent is unavailable.');
  return { request, agentId: agent.id };
}

export async function checkHostedArtifactPrompt(session: WorkspaceSession, expectedTenant: string, send = fetch): Promise<string> {
  const { request, agentId } = await mainAgent(session, expectedTenant, send);
  await previewAgentPromptApiV1AgentsAgentIdPromptBlocksPreviewPost({ ...request(), path: { agent_id: agentId }, body: {} });
  return `${expectedTenant}: MainAgent prompt preview passed against the hosted API.`;
}

export async function installProjectBrief(session: WorkspaceSession, expectedTenant: string, send = fetch): Promise<string> {
  const { request, agentId } = await mainAgent(session, expectedTenant, send);
  const existing = (await listArtifactTypesApiV1ArtifactTypesGet({ ...request(), query: { name: projectBriefType, include_unavailable: true } })).data;
  if (existing.length) {
    const record = (await getArtifactTypeApiV1ArtifactTypesArtifactTypeIdGet({ ...request(), path: { artifact_type_id: existing[0].id } })).data;
    if (record.name !== projectBriefType || record.body !== projectBriefDefinition.body) throw new Error('A different artifact already uses this demo name.');
    const assigned = (await listAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGet({ ...request(), path: { agent_id: agentId } })).data;
    if (!assigned.some(value => value.id === record.id)) throw new Error('The existing demo is not assigned to the main agent.');
    return record.id;
  }
  const created = (await createArtifactTypeApiV1ArtifactTypesPost({ ...request(), body: { ...projectBriefDefinition, agent_ids: [agentId] } })).data;
  if (!created.id) throw new Error('The artifact registration could not be confirmed.');
  return created.id;
}
