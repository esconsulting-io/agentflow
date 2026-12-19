import {
  createReportSession, mountReportWorkflow, mountTasksTableWorkflow,
  registerAutomationReader, registerDatasetArtifact, registerPlan,
} from '@esconsulting-io/acorn-ui-elements';
import type { ChatArtifactSelection } from './live-chat.ts';
import { projectChatArtifact } from './live-chat-workspace-view.ts';

export function mountArtifactTypeSample(container: HTMLElement, selection: ChatArtifactSelection) {
  const artifact = projectChatArtifact(selection);
  const body = artifact?.status === 'ready' ? artifact.body : undefined;
  const doc = container.ownerDocument;
  let dispose: (() => void) | undefined;

  switch (body?.kind) {
    case 'prepared': {
      const actions = doc.createElement('div');
      dispose = body.mount(container, actions);
      break;
    }
    case 'report': {
      const session = createReportSession(body.value);
      const view = mountReportWorkflow(container, { session });
      dispose = () => view.dispose();
      break;
    }
    case 'tasks_table': {
      const view = mountTasksTableWorkflow(container, body.options);
      dispose = () => view.dispose();
      break;
    }
    case 'dataset': {
      registerDatasetArtifact();
      const value = body.value;
      const preview = value.state === 'ready' && value.presentation?.kind === 'chart'
        ? { ...value, title: undefined, chartLayout: 'embedded-report' as const } : value;
      container.append(Object.assign(doc.createElement('acorn-dataset-artifact'), { value: preview }));
      break;
    }
    case 'draft_plan':
      registerPlan();
      container.append(Object.assign(doc.createElement('acorn-plan'), { value: body.value }));
      break;
    case 'automation':
      registerAutomationReader();
      container.append(Object.assign(doc.createElement('acorn-automation-reader'), { value: body.value }));
      break;
  }

  return () => {
    dispose?.();
    selection.release?.();
    container.replaceChildren();
  };
}
