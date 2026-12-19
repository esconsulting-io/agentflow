import { createApp, h } from 'vue';
import { AgentFlowConversation } from '@esconsulting-io/acorn-ui-agentflow';
import { AcornText } from '@esconsulting-io/acorn-ui-vue';
import { projectBriefPreview } from '../../fixtures/project-brief-preview';
import { siteArtifactRenderers } from '../../../src/artifacts/project-brief/renderers';
import '@esconsulting-io/acorn-ui-elements/styles.css';
import '@esconsulting-io/acorn-ui-agentflow/styles.css';
import '../../../src/theme.css';

createApp({ render: () => [
  h(AcornText, () => h('p', 'Local sample data · app-owned Vue renderer · no model or backend writes')),
  h(AgentFlowConversation, { repository: projectBriefPreview, mode: 'workspace', artifactRenderers: siteArtifactRenderers }),
] }).mount('#app');
