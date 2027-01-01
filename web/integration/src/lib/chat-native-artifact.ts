import { prepareSavedDatasetArtifact } from '@es-agentflow/acorn-ui-elements';
import type {
  AutomationStep, ChatNativeArtifactBody, ModelPanelTurn, ModelPanelVote,
  PythonExecutionFile, SavedDatasetContent,
} from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText, isChatDatasetKind, podcastAsset, positiveInteger, readArtifactPlan } from './chat-artifact-data.js';
import { chatFilePreviewKind } from './chat-file-preview-kind.js';
import { mountDocumentReader, saveArtifactBlob } from './chat-saved-artifact-files.js';
import { warehouseQuery } from './chat-query-artifact.js';
import { combinedChart } from './chat-visual-artifact.js';
import { projectTaskArtifact } from './chat-task-artifact.js';
import { formatModelName, withModelLabels } from './model-display.js';
import type { ChatArtifactSelection } from './live-chat.js';

type Thread = Extract<ChatNativeArtifactBody, { kind: 'email_thread' }>;
const threads = new WeakMap<NonNullable<ChatArtifactSelection['value']>, Thread>();
type MediaBody = Extract<ChatNativeArtifactBody, { snapshot: unknown }>;
type MediaContent = NonNullable<MediaBody['snapshot']['content']>;
type DatasetBody = Extract<ChatNativeArtifactBody, { kind: 'dataset' }>;
export type ChatMediaAdapter = MediaBody['adapter'];

const texts = (value: unknown) => Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
const nonnegative = (value: unknown) => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : undefined;
const defaultMediaAdapter: ChatMediaAdapter = {};
const mediaBodies = new WeakMap<ChatArtifactSelection, {
  source: ChatArtifactSelection['value']; state: ChatArtifactSelection['ref']['state']; canWrite: boolean; body: MediaBody;
}>();
const datasetBodies = new WeakMap<ChatArtifactSelection, {
  source: ChatArtifactSelection['value']; failed: boolean; body: DatasetBody;
}>();

function modelTurns(value: unknown): ModelPanelTurn[] {
  const turns = artifactRows(value).flatMap((row, index) => {
    const speaker = artifactText(row.speaker);
    if (!speaker?.trim()) return [];
    return [{
      model: artifactText(row.model), provider: artifactText(row.provider),
      turn: {
        id: 'turn-' + index, speaker, round: positiveInteger(row.round) ?? 1,
        argument: artifactText(row.argument) ?? '', deliberationLabel: artifactText(row.deliberation_style),
        failed: row.failed === true, streaming: row.streaming === true,
      },
    }];
  });
  return withModelLabels(turns).map(({ model, provider, label, turn }) => ({
    ...turn, model, provider, modelLabel: model ? label : undefined,
  }));
}

function modelVotes(value: unknown): ModelPanelVote[] {
  const votes = artifactRows(value).flatMap((row, index) => {
    const speaker = artifactText(row.speaker);
    return speaker?.trim() ? [{
      model: artifactText(row.model), provider: artifactText(row.provider),
      vote: {
        id: 'vote-' + index, speaker,
        vote: Array.isArray(row.vote) ? texts(row.vote) : artifactText(row.vote) ?? null,
      },
    }] : [];
  });
  return withModelLabels(votes).map(({ model, label, vote }) => ({
    ...vote, modelLabel: model ? label : undefined,
  }));
}

function automationSteps(value: unknown, depth = 0, prefix = 'step'): AutomationStep[] {
  if (depth > 8) return [];
  return artifactRows(value).flatMap((row, index) => {
    const label = artifactText(row.label ?? row.name);
    if (!label?.trim()) return [];
    const id = prefix + '-' + index;
    const kind = row.kind === 'split' || row.kind === 'loop' || row.kind === 'exit' ? row.kind : 'action';
    const loop = artifactRecord(row.loop);
    return [{
      id, kind, label, subtitle: artifactText(row.subtitle), typeLabel: artifactText(row.typeLabel ?? row.nodeType),
      branches: kind === 'split' ? artifactRows(row.branches).map((branch, position) => ({
        id: id + '-branch-' + position, label: artifactText(branch.label), condition: artifactText(branch.condition),
        steps: automationSteps(branch.steps, depth + 1, id + '-' + position),
      })) : undefined,
      loop: kind === 'loop' ? { body: automationSteps(loop.body, depth + 1, id), summary: artifactText(loop.summary) } : undefined,
    }];
  });
}

function pythonFiles(value: unknown): PythonExecutionFile[] {
  const files = new Map<string, PythonExecutionFile>();
  for (const file of artifactRows(value)) {
    const path = artifactText(file.path);
    const size = nonnegative(file.size_bytes ?? file.sizeBytes);
    if (path?.trim()) files.set(path, { path, sizeBytes: Number.isSafeInteger(size) ? size : undefined });
  }
  return [...files.values()];
}

function projectMedia(
  selection: ChatArtifactSelection,
  source: NonNullable<ChatArtifactSelection['value']>,
  kind: MediaBody['kind'],
  canWrite: boolean,
): MediaBody {
  const retained = mediaBodies.get(selection);
  if (retained?.source === source && retained.state === selection.ref.state && retained.canWrite === canWrite) {
    return retained.body;
  }
  const body = prepareChatMedia(source, kind, selection.ref.state === 'error', canWrite);
  mediaBodies.set(selection, { source, state: selection.ref.state, canWrite, body });
  return body;
}

export function prepareChatMedia(
  source: NonNullable<ChatArtifactSelection['value']>,
  kind: MediaBody['kind'],
  failed: boolean,
  canWrite: boolean,
): MediaBody {
  const data = artifactRecord(source.content);
  const html = artifactText(data.html) ?? '';
  let content: MediaContent;
  switch (kind) {
    case 'podcast_episode': {
      const asset = podcastAsset(data);
      const scriptModel = artifactText(data.script_model);
      content = {
        type: kind, asset,
        transcript: artifactRows(data.script).flatMap(row => {
          const text = artifactText(row.text);
          return text?.trim() ? [{ text, speaker: artifactText(row.speaker_name ?? row.speaker)?.trim() || 'Host' }] : [];
        }),
        voices: [artifactText(data.voice_a_id) || 'ara', artifactText(data.voice_b_id) || 'rex'],
        hosts: texts(data.hosts), durationSeconds: nonnegative(data.duration_seconds),
        sizeBytes: nonnegative(data.size_bytes), scriptModel: scriptModel ? formatModelName(scriptModel) : undefined,
        disclosure: artifactText(data.ai_disclosure),
        regenerationBlocked: canWrite ? undefined : 'This conversation is read only.',
      };
      break;
    }
    case 'magazine':
      content = { type: kind, html };
      break;
    case 'html_canvas':
      content = { type: kind, html, imageSources: [] };
      break;
    case 'motion_html_canvas':
      content = {
        type: kind, html, imageSources: [],
        aspectRatio: data.aspect_ratio === '1:1' || data.aspect_ratio === '9:16' ? data.aspect_ratio : '16:9',
        durationSeconds: nonnegative(data.duration_seconds), frameCount: nonnegative(data.frame_count),
      };
      break;
  }
  const hasContent = 'html' in content ? Boolean(content.html.trim()) : Boolean(content.asset);
  const status = failed ? 'error' : source.generating ? 'loading' : hasContent ? 'ready' : 'empty';
  const savedState = source.artifactState ?? {};
  return {
    kind, adapter: source.media ?? defaultMediaAdapter,
    snapshot: {
      context: { id: source.id }, contentKey: source.id, title: source.title, status, content,
      description: artifactText(data.description ?? data.source_summary),
      viewed: savedState.viewed === true, downloaded: savedState.downloaded === true,
    },
  };
}

type History = Extract<ChatNativeArtifactBody, { kind: 'message_history' }>;
const histories = new WeakMap<NonNullable<ChatArtifactSelection['value']>, History>();

function attachmentActions(read: NonNullable<ChatArtifactSelection['value']>['loadFile']): Thread['options']['files'] {
  return read && {
    preview(file) {
      if (!chatFilePreviewKind(file.name, file.mimeType)) return;
      return container => mountDocumentReader(container, null, {
        id: file.file_id, key: file.file_id, name: file.name, mimeType: file.mimeType,
      }, { read: signal => read(file.file_id, signal), previewCsv: /\.csv$/i.test(file.name), variant: 'full' });
    },
    async download(file, doc, signal) {
      const blob = await read(file.file_id, signal);
      if (!signal.aborted) saveArtifactBlob(blob, file.name, doc);
    },
  };
}

export function projectNativeArtifact(
  selection: ChatArtifactSelection,
  source: NonNullable<ChatArtifactSelection['value']>,
  canWrite: boolean,
  onClose: () => void,
): ChatNativeArtifactBody | undefined {
  const { id, type, title, generating } = source;
  const data = artifactRecord(source.content);
  const failed = selection.ref.state === 'error';
  if (type === 'message_history') {
    const cached = histories.get(source);
    const onSend = canWrite && !failed && !generating ? source.sendMessageReply : undefined;
    if (cached && cached.options.onSend === onSend && cached.options.onLoadThread === source.loadMessageThread) return cached;
    const body: History = { kind: type, options: {
      id, messages: data.messages as History['options']['messages'],
      destination: artifactText(data.destination), threadId: artifactText(data.threadId),
      fileActions: attachmentActions(source.loadFile), onSend, onLoadThread: source.loadMessageThread,
    } };
    histories.set(source, body);
    return body;
  }
  if (type === 'email_thread') {
    const cached = threads.get(source);
    const onReply = canWrite ? source.replyToEmail : undefined;
    const onArchive = canWrite ? source.archiveEmailThread : undefined;
    if (cached && cached.options.onReply === onReply && cached.options.onArchive === onArchive) return cached;
    const read = source.loadFile;
    const body: Thread = { kind: type, options: {
      subject: title, messages: data.messages as Thread['options']['messages'],
      onReply, onArchive,
      files: attachmentActions(read),
    } };
    threads.set(source, body);
    return body;
  }
  const datasetType = type === 'chart' && typeof data.kind === 'string' ? data.kind + '_chart' : type;
  if (datasetType === 'combo_chart' || isChatDatasetKind(datasetType)) {
    const streamStatus = source.artifactState?.stream_status ?? source.artifactState?.status;
    const datasetFailed = failed || streamStatus === 'error' || streamStatus === 'failed' || streamStatus === 'cancelled';
    const retained = datasetBodies.get(selection);
    if (retained?.source === source && retained.failed === datasetFailed) return retained.body;
    const chartLayout = type === 'chart' || type === 'table' || type === 'metric' ? undefined : 'embedded-report';
    const body: DatasetBody = {
      kind: 'dataset',
      value: {
        ...(datasetFailed ? { id, title, state: 'unavailable' }
          : generating || streamStatus === 'pending' ? { id, title, state: 'loading', loadingShape: type === 'metric' ? 'kpi' : type === 'table' ? 'table' : 'chart' }
          : datasetType === 'combo_chart' ? combinedChart(id, data, title)
          : prepareSavedDatasetArtifact(id, datasetType, { ...data, title: artifactText(data.title) ?? title } as SavedDatasetContent)),
        chartLayout,
      },
    };
    datasetBodies.set(selection, { source, failed: datasetFailed, body });
    return body;
  }
  switch (type) {
    case 'warehouse_query_result': {
      const status = source.artifactState?.stream_status ?? source.artifactState?.status;
      if (failed || status === 'error' || status === 'failed' || status === 'cancelled') {
        return { kind: type, value: { id, title, columns: [], rows: [], state: 'unavailable' } };
      }
      return { kind: type, value: warehouseQuery(id, title, data) };
    }
    case 'draft_plan': {
      const plan = readArtifactPlan(data);
      return { kind: type, value: {
        id, ...plan, state: failed ? 'failed' : generating ? 'streaming' : 'ready',
        onChange: canWrite && !generating && !failed && positiveInteger(data.version) ? selection.changePlan : undefined,
      } };
    }
    case 'runtime_result':
    case 'python_execution_result': {
      const dataset = artifactRecord(data.dataset);
      const language = type === 'python_execution_result' ? 'python' : data.language;
      if (language !== 'python' && language !== 'javascript' && language !== 'typescript' && language !== 'bash') return;
      return { kind: type, value: {
        language,
        datasetTruncated: dataset.truncated === true,
        stdoutLimit: data.stdout_truncated === true ? positiveInteger(data.stdout_char_limit) : undefined,
        resultKind: typeof data.result === 'object' ? 'json' : 'text',
        id, title, state: generating ? 'loading' : failed && !Object.keys(data).length ? 'error' : 'ready',
        outcome: data.status === 'error' ? 'error' : data.status === 'success' ? 'success' : 'unknown',
        code: artifactText(data.code), filename: artifactText(data.filename), stdout: artifactText(data.stdout),
        stderr: artifactText(data.stderr ?? data.error), files: pythonFiles(data.files),
        resultText: data.result == null ? undefined : artifactText(data.result) ?? JSON.stringify(data.result, null, 2),
      } };
    }
    case 'model_council': {
      const rawAnalysis = artifactRecord(data.rapporteur).analysis;
      const analysis = artifactRecord(rawAnalysis);
      return { kind: type, value: {
        id, turns: modelTurns(data.turns), question: artifactText(data.question), phase: artifactText(data.phase),
        orchestrationMode: artifactText(data.orchestration_mode), rounds: positiveInteger(data.rounds),
        synthesis: artifactText(data.synthesis), degraded: data.degraded === true, judgmentTypes: texts(data.judgment_type),
        rapporteurAnalysis: rawAnalysis && typeof rawAnalysis === 'object' && !Array.isArray(rawAnalysis) ? {
          consensus: texts(analysis.consensus), contradictions: texts(analysis.contradictions),
          partialCoverage: texts(analysis.partial_coverage), uniqueInsights: texts(analysis.unique_insights),
          blindSpots: texts(analysis.blind_spots),
        } : null,
      } };
    }
    case 'model_election': {
      const tally = artifactRecord(data.tally);
      return { kind: type, value: {
        id, turns: modelTurns(data.turns), question: artifactText(data.question), phase: artifactText(data.phase),
        orchestrationMode: artifactText(data.orchestration_mode), rounds: positiveInteger(data.rounds),
        ballotType: artifactText(data.ballot_type), votes: modelVotes(data.votes),
        tally: Object.keys(tally).length ? {
          winners: texts(tally.winners),
          options: artifactRows(tally.options).flatMap((row, index) => {
            const label = artifactText(row.option);
            const votes = nonnegative(row.votes);
            return label?.trim() && votes !== undefined ? [{ id: 'option-' + index, label, votes }] : [];
          }),
        } : undefined,
      } };
    }
    case 'automation': {
      const state = source.artifactState ?? {};
      const status = artifactText(data.status ?? state.status)?.toLowerCase();
      const steps = automationSteps(data.steps ?? artifactRecord(data.workflow).steps);
      const triggers = artifactRows(data.triggers).flatMap((row, index) => {
        const label = artifactText(row.label ?? row.name ?? row.triggerText ?? row.type);
        return label?.trim() ? [{ id: 'trigger-' + index, label }] : [];
      });
      if (!triggers.length && typeof data.triggerText === 'string' && data.triggerText.trim()) {
        triggers.push({ id: 'trigger', label: data.triggerText });
      }
      const deleted = status === 'archived' || status === 'deleted' || data.deleted === true || state.deleted === true;
      return { kind: type, value: {
        id, name: artifactText(data.name) ?? title, lastError: artifactText(data.lastError ?? state.last_error),
        state: failed ? 'error' : generating ? 'loading' : 'ready',
        status: deleted ? 'deleted' : status === 'active' || status === 'paused' || status === 'draft' ? status : 'unknown',
        workflow: {
          steps, triggers, state: deleted ? 'deleted' : steps.length ? 'ready' : 'unattached',
          message: !steps.length && !deleted && (data.automationUuid || data.journeyUuid) ? 'The workflow definition is unavailable in this workspace.' : undefined,
        },
      } };
    }
    case 'magazine':
    case 'html_canvas':
    case 'motion_html_canvas':
    case 'podcast_episode':
      return projectMedia(selection, source, type, canWrite);
    case 'draft_task':
    case 'draft_linear_issue':
    case 'tasks_table':
      return projectTaskArtifact(selection, source, type, onClose);
  }
}
