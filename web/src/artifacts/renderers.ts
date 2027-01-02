import { h } from 'vue';
import { AcornText } from '@es-agentflow/acorn-ui-vue';
import type { ChatArtifactRenderers } from '../../integration/dist/index.js';
import ProjectBriefArtifact from './project-brief/ProjectBriefArtifact.vue';
import { parseProjectBrief, projectBriefType } from './project-brief/definition';

import type { ChatRepository } from '../../integration/dist/index.js';
import { sharedArtifactRenderers } from './shared-renderers';
export type { GuardrailDefinition, KnowledgeBaseDefinition } from './shared-renderers';

export function siteArtifactRenderers(repository: ChatRepository) {
  return {
    ...sharedArtifactRenderers(repository),
    [projectBriefType]: ({ artifact }) => artifact.generating
      ? h(AcornText, () => h('p', 'Preparing project brief…'))
      : h(ProjectBriefArtifact, { value: parseProjectBrief(artifact.content) }),
  } satisfies ChatArtifactRenderers;
}
