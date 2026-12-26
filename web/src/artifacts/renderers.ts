import { z } from 'zod';
import AgentDraft from './AgentDraft.vue';
import DataDictionary from './DataDictionary.vue';
import Recommendations from './Recommendations.vue';
import { h } from 'vue';
import { AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ChatArtifactRenderers } from '@es-agentflow/acorn-ui-agentflow';
import ProjectBriefArtifact from './project-brief/ProjectBriefArtifact.vue';
import { parseProjectBrief, projectBriefType } from './project-brief/definition';

const agentDraft = z.object({
  definition: z.looseObject({
    name: z.string().min(1), label: z.string().nullish(), description: z.string().optional(),
    llm_config: z.looseObject({}).nullish(),
    available: z.boolean().optional(), max_turns: z.number().optional(),
    block_mutations: z.array(z.looseObject({ body: z.string() })).optional(),
  }),
});
const dictionary = z.object({
  summary: z.string().trim().min(1),
  rows: z.array(z.object({ name: z.string().min(1), kind: z.string().min(1), definition: z.string() })),
});
const recommendation = z.object({ action: z.string().min(1), reason: z.string().min(1) });
const recommendations = z.object({ rows: z.array(recommendation) });

export const siteArtifactRenderers = {
  draft_agent: ({ artifact, headerStatus, headerActions, reviewAgentDraft, signal }) => artifact.generating
    ? h(AcornText, () => h('p', 'Drafting agent…'))
    : h(AgentDraft, { headerStatus, headerActions, reviewAgentDraft, signal, ...agentDraft.parse(artifact.content), title: artifact.title, state: artifact.artifactState }),
  data_dictionary: ({ artifact }) => artifact.generating
    ? h(AcornText, () => h('p', 'Preparing data dictionary…'))
    : h(DataDictionary, dictionary.parse(artifact.content)),
  action_list: ({ artifact }) => artifact.generating
    ? h(AcornText, () => h('p', 'Preparing recommendations…'))
    : h(Recommendations, recommendations.parse(artifact.content)),
  [projectBriefType]: ({ artifact }) => artifact.generating
    ? h(AcornText, () => h('p', 'Preparing project brief…'))
    : h(ProjectBriefArtifact, { value: parseProjectBrief(artifact.content) }),
} satisfies ChatArtifactRenderers;
