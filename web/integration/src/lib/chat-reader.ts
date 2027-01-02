import {
  mountLinearIssueDraftWorkflow, mountTaskDraftWorkflow, mountTasksTableWorkflow,
  registerAutomationReader, registerModelCouncilReader, registerModelElectionReader, registerPlan, registerQueryReader,
  type ChatNativeArtifactBody, type ChatWorkspaceArtifact,
} from '@es-agentflow/acorn-ui-elements';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';

type Prepared = Extract<Extract<ChatWorkspaceArtifact, { status: 'ready' }>['body'], { kind: 'prepared' }>;
type Mount = Prepared['mount'];

function reader(tag: string, register: () => unknown, value: unknown): Mount {
  return container => {
    register();
    const element = container.ownerDocument.createElement(tag);
    Object.assign(element, { value });
    container.append(element);
    return () => element.remove();
  };
}

function chooseMount(body: ChatNativeArtifactBody): Mount | undefined {
  switch (body.kind) {
    case 'warehouse_query_result': return reader('acorn-query-reader', registerQueryReader, body.value);
    case 'draft_plan': return reader('acorn-plan', registerPlan, body.value);
    case 'automation': return reader('acorn-automation-reader', registerAutomationReader, body.value);
    case 'model_council': return reader('acorn-model-council-reader', registerModelCouncilReader, body.value);
    case 'model_election': return reader('acorn-model-election-reader', registerModelElectionReader, body.value);
    case 'draft_task': return container => {
      const view = mountTaskDraftWorkflow(container, body.options);
      return () => view.dispose();
    };
    case 'draft_linear_issue': return container => {
      const view = mountLinearIssueDraftWorkflow(container, body.options);
      return () => view.dispose();
    };
    case 'tasks_table': return container => {
      const view = mountTasksTableWorkflow(container, body.options);
      return () => view.dispose();
    };
  }
}

const retained = new WeakMap<ChatArtifactSelection, {
  source: ChatArtifact;
  writable: boolean;
  kind: ChatNativeArtifactBody['kind'];
  action: ChatArtifactSelection['changePlan'];
  body: Prepared;
}>();

export function selectChatReader(selection: ChatArtifactSelection, source: ChatArtifact, writable: boolean,
  projection: ChatNativeArtifactBody,
): ChatNativeArtifactBody | Prepared {
  const cached = retained.get(selection);
  const action = projection.kind === 'draft_plan' ? projection.value.onChange ?? undefined : undefined;
  if (cached?.source === source && cached.writable === writable &&
      cached.kind === projection.kind && cached.action === action) return cached.body;
  const mount = chooseMount(projection);
  if (!mount) return projection;
  const body: Prepared = { kind: 'prepared', mount };
  retained.set(selection, { source, writable, kind: projection.kind, action, body });
  return body;
}
