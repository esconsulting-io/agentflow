import {
  createLinearIssueDraftSession, createTaskDraftSession, createTasksTableSession,
  type LinearIssueDraftSource, type TaskDraftAssignee, type TasksTableTask,
} from '@es-agentflow/acorn-ui-core';
import type { ChatNativeArtifactBody } from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText } from './chat-artifact-data.js';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';

type TaskKind = 'draft_task' | 'draft_linear_issue' | 'tasks_table';
type TaskBody = Extract<ChatNativeArtifactBody, { kind: TaskKind }>;
const projections = new WeakMap<ChatArtifactSelection, {
  source: ChatArtifact;
  body: TaskBody;
  update: (source: ChatArtifact) => void;
}>();

function choice(value: unknown) {
  const row = artifactRecord(value);
  const id = artifactText(row.id ?? row.userId ?? row.uuid);
  const label = artifactText(row.name ?? row.label ?? row.email);
  return id?.trim() && label?.trim() ? { id, label } : null;
}

function assignees(value: unknown): TaskDraftAssignee[] {
  return artifactRows(value).flatMap(row => {
    const item = choice(row);
    return item ? [item] : [];
  });
}

function date(value: unknown): string {
  const label = artifactText(value)?.slice(0, 10) ?? '';
  if (!/^(?!0000)\d{4}-\d{2}-\d{2}$/.test(label)) return '';
  const parsed = new Date(label + 'T00:00:00Z');
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === label ? label : '';
}

function relatedRecord(value: unknown) {
  const record = choice(value);
  return record ? { ...record, type: artifactText(artifactRecord(value).type) } : null;
}

function taskSource(source: ChatArtifact) {
  const content = artifactRecord(source.content);
  const created = source.artifactState?.created === true;
  return {
    draft: {
      name: artifactText(content.name) ?? '', description: artifactText(content.description) ?? '',
      dueDate: date(content.dueAt), assignees: assignees(content.assignees), record: relatedRecord(content.record),
    },
    status: created ? 'created' as const : 'draft' as const,
    message: created ? undefined : 'Task creation is unavailable in this workspace.',
  };
}

function issueSource(source: ChatArtifact): LinearIssueDraftSource {
  const content = artifactRecord(source.content);
  const state = source.artifactState ?? {};
  const priority = content.priority;
  const identifier = artifactText(state.issue_identifier);
  const url = artifactText(state.issue_url);
  const issue = identifier?.trim() && url && /^https:\/\//i.test(url) ? { identifier, url } : undefined;
  const status = state.discarded === true ? 'discarded' as const : state.created === true || issue ? 'created' as const : 'draft' as const;
  return {
    draft: {
      title: artifactText(content.title) ?? '', description: artifactText(content.description) ?? '',
      team: choice(content.team), assignee: choice(content.assignee), project: choice(content.project),
      status: choice(content.status), cycle: choice(content.cycle), labels: assignees(content.labels),
      priority: priority === 'urgent' || priority === 'high' || priority === 'medium' || priority === 'low' ? priority : 'none' as const,
      dueDate: date(content.due_date), estimate: typeof content.estimate === 'number' && Number.isFinite(content.estimate)
        ? String(content.estimate) : artifactText(content.estimate) ?? '',
    },
    status, issue, message: status === 'draft' ? 'Linear issue creation is unavailable in this workspace.' : undefined,
  };
}

function tableSource(source: ChatArtifact) {
  const content = artifactRecord(source.content);
  const tasks = new Map<string, TasksTableTask>();
  for (const row of artifactRows(content.tasks ?? content.preview_tasks)) {
    const id = artifactText(row.id ?? row.uuid), name = artifactText(row.name);
    if (!id?.trim() || !name?.trim()) continue;
    const priority = artifactText(row.priority)?.toLowerCase();
    const dueDate = date(row.dueAt ?? row.due_at ?? row.due);
    const dueLabel = artifactText(row.due) || dueDate;
    const record = relatedRecord(row.record);
    const people = assignees(row.assignees);
    tasks.set(id, {
      id, name, completed: row.completed === true || row.status === 'Done',
      priority: priority === 'high' || priority === 'urgent' ? 'high' : priority === 'low' ? 'low' : 'medium',
      record, assignees: people, due: dueDate ? { kind: 'date', value: dueDate, label: dueLabel } : null,
    });
  }
  const ids = Array.isArray(content.taskUuids) ? content.taskUuids : [];
  const unavailable = !tasks.size && ids.length > 0;
  return {
    id: source.id, label: source.title, tasks: [...tasks.values()],
    status: source.generating ? 'loading' as const : unavailable ? 'error' as const : 'ready' as const,
    message: unavailable ? 'Linked task details require a task service provided by the host.' : undefined,
  };
}

export function projectTaskArtifact(
  selection: ChatArtifactSelection, source: ChatArtifact, kind: TaskKind, onClose: () => void,
): TaskBody {
  const retained = projections.get(selection);
  if (retained) {
    if (retained.source !== source) {
      retained.source = source;
      retained.update(source);
    }
    return retained.body;
  }
  const artifactId = source.id;
  let body: TaskBody;
  let update: (next: ChatArtifact) => void;
  let dispose: () => void;
  if (kind === 'draft_task') {
    const value = taskSource(source);
    const session = createTaskDraftSession({ artifactId, canEdit: false, canCreate: false, persistDraft: false }, value, {
      async create() { return { status: 'failed', message: 'Task creation is unavailable in this workspace.' }; },
    });
    body = { kind, options: { session, adapter: { assignees: value.draft.assignees }, onClose } };
    update = next => session.acceptSource(taskSource(next));
    dispose = () => session.dispose();
  } else if (kind === 'draft_linear_issue') {
    const session = createLinearIssueDraftSession({ artifactId, canEdit: false, canCreate: false, canDiscard: false }, issueSource(source), {
      async save() { throw new Error('Issue editing is unavailable in this workspace.'); },
      async create() { return { status: 'failed', message: 'Issue creation is unavailable in this workspace.' }; },
      async discard() { return { status: 'failed', message: 'Discard is unavailable in this workspace.' }; },
    });
    body = { kind, options: { session, onClose } };
    update = next => session.acceptSource(issueSource(next));
    dispose = () => session.dispose();
  } else {
    const session = createTasksTableSession(tableSource(source), {});
    body = { kind, options: { session, adapter: { assignees: [] } } };
    update = next => session.acceptSource(tableSource(next));
    dispose = () => session.dispose();
  }
  projections.set(selection, { source, body, update });
  selection.release = () => {
    dispose();
    projections.delete(selection);
  };
  return body;
}
