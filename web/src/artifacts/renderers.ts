import { z } from 'zod';
import Recommendations from './Recommendations.vue';
import { h } from 'vue';
import { AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ChatArtifactRenderers } from '@es-agentflow/acorn-ui-agentflow';
import ProjectBriefArtifact from './project-brief/ProjectBriefArtifact.vue';
import { parseProjectBrief, projectBriefType } from './project-brief/definition';

const recommendation = z.object({ action: z.string().min(1), reason: z.string().min(1) });
const recommendations = z.object({ rows: z.array(recommendation) });

export const siteArtifactRenderers = {
  action_list: ({ artifact }) => artifact.generating
    ? h(AcornText, () => h('p', 'Preparing recommendations…'))
    : h(Recommendations, recommendations.parse(artifact.content)),
  [projectBriefType]: ({ artifact }) => artifact.generating
    ? h(AcornText, () => h('p', 'Preparing project brief…'))
    : h(ProjectBriefArtifact, { value: parseProjectBrief(artifact.content) }),
} satisfies ChatArtifactRenderers;
