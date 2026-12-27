import { createApp, h } from 'vue';
import { AgentFlowConversation } from '@es-agentflow/acorn-ui-agentflow';
import { AcornText } from '@es-agentflow/acorn-ui-vue';
import { projectBriefPreview } from '../../fixtures/project-brief-preview';
import { siteArtifactRenderers } from '../../../src/artifacts/renderers';
import '@es-agentflow/acorn-ui-elements/styles.css';
import '@es-agentflow/acorn-ui-agentflow/styles.css';
import '../../../src/theme.css';

createApp({ render: () => [
  h(AcornText, () => h('p', 'Local sample data · app-owned Vue renderer · no model or backend writes')),
  h(AgentFlowConversation, { repository: projectBriefPreview, mode: 'workspace', artifactRenderers: siteArtifactRenderers(projectBriefPreview) }),
] }).mount('#app');
