import AgentAutomation from './AgentAutomation.vue';
import { scheduleRef, waitRef, type AutomationTransport } from './automation';
import { z } from 'zod';
import Recommendations from './Recommendations.vue';
import { h } from 'vue';
import { AcornText, AcornLoadingIndicator } from '@es-agentflow/acorn-ui-vue';
import type { ChatArtifactRenderers } from '@es-agentflow/acorn-ui-agentflow';
import ProjectBriefArtifact from './project-brief/ProjectBriefArtifact.vue';
import { parseProjectBrief, projectBriefType } from './project-brief/definition';

const recommendation = z.object({ action: z.string().min(1), reason: z.string().min(1) });
const recommendations = z.object({ rows: z.array(recommendation) });

export const siteArtifactRenderers = {
  action_list: ({ artifact }) =>
    artifact.generating
      ? h(AcornText, () => h('p', 'Preparing recommendations…'))
      : h(Recommendations, recommendations.parse(artifact.content)),
  [projectBriefType]: ({ artifact }) =>
    artifact.generating
      ? h(AcornText, () => h('p', 'Preparing project brief…'))
      : h(ProjectBriefArtifact, { value: parseProjectBrief(artifact.content) }),
} satisfies ChatArtifactRenderers;

export function automationRenderers(transport: AutomationTransport): ChatArtifactRenderers {
  function render({ conversationId, artifact, canWrite }: Parameters<ChatArtifactRenderers[string]>[0]) {
    if (artifact.generating) return h(AcornLoadingIndicator, { variant: 'spinner' });
    const schedule = artifact.type === 'automation' ? scheduleRef.safeParse(artifact.content).data : undefined;
    const wait = artifact.type === 'agent_wait' ? waitRef.safeParse(artifact.content).data : undefined;
    const record = schedule
      ? { kind: 'recurring' as const, id: schedule.automationUuid }
      : wait
        ? { kind: 'wait' as const, ...wait }
        : null;
    if (!record) return h(AcornText, () => h('p', artifact.title));
    return h(AgentAutomation, { key: conversationId + ':' + record.id, record, conversationId, transport, canWrite });
  }
  return { ...siteArtifactRenderers, automation: render, agent_wait: render };
}
