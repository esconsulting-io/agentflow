import { h } from 'vue';
import { AcornText } from '@esconsulting-io/acorn-ui-vue';
import type { ChatArtifactRenderers } from '@esconsulting-io/acorn-ui-agentflow';
import ProjectBriefArtifact from './ProjectBriefArtifact.vue';
import { parseProjectBrief, projectBriefType } from './definition';

export const siteArtifactRenderers = {
  [projectBriefType]: ({ artifact }) => artifact.generating
    ? h(AcornText, () => h('p', 'Preparing project brief…'))
    : h(ProjectBriefArtifact, { value: parseProjectBrief(artifact.content) }),
} satisfies ChatArtifactRenderers;
