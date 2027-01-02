import {
  mountMediaInspection, registerEmptyState, registerMeetingList, registerStructuredContentRenderer,
} from '@es-agentflow/acorn-ui-elements';
import type {
  ChatWorkspaceArtifact, EmptyStateElement, MeetingListElement, ReportHost, StructuredContentBlock, StructuredContentRendererElement,
} from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText, positiveInteger, preparedChatArtifactTypes, savedArtifactFile } from './chat-artifact-data.js';
import { mountSavedDraft } from './chat-saved-draft-viewer.js';
import { mountRecordsTable, prepareRecordsTable } from './chat-records-table.js';
import { mountSavedFile, saveArtifactBlob } from './chat-saved-artifact-files.js';
import { projectWorkbook } from './chat-spreadsheet-artifact.js';
import { visualArtifactBlocks } from './chat-visual-artifact.js';
import { mediaReadError, retryRead } from './read-recovery.js';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';

type PreparedBody = Extract<Extract<ChatWorkspaceArtifact, { status: 'ready' }>['body'], { kind: 'prepared' }>;
const mounted = new WeakMap<ChatArtifactSelection, { source: ChatArtifact; body: PreparedBody }>();
const reportHosts = new WeakMap<ChatArtifactSelection, {
  lifetime: AbortController;
  viewer?: ReportHost;
  editor?: ReportHost;
}>();

export function reportArtifactHost(selection: ChatArtifactSelection, canWrite: boolean): ReportHost | undefined {
  if (!selection.value?.download) return undefined;
  let retained = reportHosts.get(selection);
  if (!retained) {
    const lifetime = new AbortController();
    retained = { lifetime };
    reportHosts.set(selection, retained);
    selection.release = () => lifetime.abort();
  }
  const signal = retained.lifetime.signal;
  const mode = canWrite && selection.value.reportImages ? 'editor' : 'viewer';
  if (retained[mode]) return retained[mode];
  const current = (request: { sourceId: string; cancelled: boolean }) => {
    const artifact = selection.value;
    if (request.cancelled || signal.aborted || artifact?.id !== request.sourceId) throw Error('The report was closed.');
    return artifact;
  };
  const host: ReportHost = {
    async export(format, source, images, request) {
      const artifact = current(request);
      if (!artifact.download) throw Error('The report was closed.');
      if (mode === 'editor' && images.some(image => !image.persisted)) {
        throw Error('The chart image couldn’t be saved. Reopen the report and try again.');
      }
      const blob = await artifact.download(format, signal);
      if (!request.cancelled && selection.value?.id === source.id && !signal.aborted) {
        saveArtifactBlob(blob, (source.title.trim() || 'Report') + '.' + format, document);
      }
    },
    ...(mode === 'editor' ? {
      async saveChart(image, index, _revision, request) {
        const adapter = current(request).reportImages;
        if (!adapter) throw Error('The report is no longer available to edit.');
        return { imageId: await adapter.upload(image, index, signal) };
      },
      async persistCharts(_source, charts, request) {
        const adapter = current(request).reportImages;
        if (!adapter) throw Error('The report is no longer available to edit.');
        await adapter.persist(charts, signal);
      },
    } satisfies Pick<ReportHost, 'saveChart' | 'persistCharts'> : {}),
  };
  retained[mode] = host;
  return host;
}

function meetingTime(row: Record<string, unknown>) {
  const start = new Date(artifactText(row.startDateTime) ?? '');
  const end = new Date(artifactText(row.endDateTime) ?? '');
  if (!Number.isFinite(start.valueOf())) return '';
  const options: Intl.DateTimeFormatOptions = { dateStyle: 'medium', timeStyle: row.isFullDay === true ? undefined : 'short' };
  const zone = artifactText(row.timezone);
  let formatter: Intl.DateTimeFormat;
  try { formatter = new Intl.DateTimeFormat(undefined, { ...options, timeZone: zone }); }
  catch { formatter = new Intl.DateTimeFormat(undefined, options); }
  return Number.isFinite(end.valueOf()) && end >= start && row.isFullDay !== true
    ? formatter.formatRange(start, end) : formatter.format(start);
}

export function mountChatBlocks(body: HTMLElement, blocks: readonly StructuredContentBlock[]) {
  registerStructuredContentRenderer();
  const reader = body.ownerDocument.createElement('acorn-structured-content-renderer') as StructuredContentRendererElement;
  reader.blocks = blocks;
  body.append(reader);
  return () => reader.remove();
}

function mountPrepared(body: HTMLElement, actions: HTMLElement, source: ChatArtifact, onClose: () => void, headerStatus?: HTMLElement): (() => void) {
  const content = artifactRecord(source.content);
  if (source.type === 'sparkline' && Array.isArray(content.values) && content.values.length === 0) {
    registerEmptyState();
    const empty = body.ownerDocument.createElement('acorn-empty-state') as EmptyStateElement;
    empty.variant = body.closest('acorn-panel[data-acorn-chat-artifact]') ? 'plain' : 'panel';
    empty.value = { heading: 'No trend data' };
    body.append(empty);
    return () => empty.remove();
  }
  const blocks = visualArtifactBlocks(source);
  if (blocks) {
    return mountChatBlocks(body, blocks);
  } else {
    switch (source.type) {
      case 'draft_skill':
      case 'draft_tool':
      case 'draft_artifact_renderer':
        return mountSavedDraft(body, source, onClose, headerStatus);
      case 'saved_file':
        return mountSavedFile(body, actions, source);
      case 'meetings': {
        registerMeetingList();
        const reader = body.ownerDocument.createElement('acorn-meeting-list') as MeetingListElement;
        reader.value = {
          id: source.id,
          meetings: artifactRows(content.meetings).flatMap((row, index) => {
            const title = artifactText(row.name);
            return title?.trim() ? [{ id: 'meeting-' + index, title, time: meetingTime(row) }] : [];
          }),
        };
        body.append(reader);
        break;
      }
      case 'generated_image': {
        const file = savedArtifactFile(source.type, content);
        const media = mountMediaInspection(body, { adapter: {
          resolveAsset: request => {
            if (!file || request.asset.id !== file.id || request.context.id !== source.id || !source.download) {
              return Promise.reject(Error('The saved image is unavailable.'));
            }
            return retryRead(signal => source.download!(undefined, signal), request.signal).catch(error => {
              request.signal.throwIfAborted();
              throw mediaReadError(error, 'image');
            });
          },
        } });
        media.update({
          context: { id: source.id }, contentKey: file?.id ?? source.id, title: source.title,
          status: file ? 'ready' : source.generating ? 'loading' : 'empty',
          content: file ? {
            type: 'generated_image', asset: { id: file.id, filename: file.name },
            alt: source.title, width: positiveInteger(content.width) ?? 0, height: positiveInteger(content.height) ?? 0,
          } : undefined,
        });
        return () => media.dispose();
      }
    }
  }
  return () => {};
}

export function projectPreparedArtifact(selection: ChatArtifactSelection, source: ChatArtifact, onClose: () => void, canWrite = false): PreparedBody | undefined {
  if (source.type === 'spreadsheet') return projectWorkbook(selection, source, canWrite);
  if (source.type !== 'records_table' && !preparedChatArtifactTypes.has(source.type)) return undefined;
  const previous = mounted.get(selection);
  if (previous?.source === source) return previous.body;
  const records = source.type === 'records_table' ? prepareRecordsTable(source) : undefined;
  if (source.type === 'records_table' && !records) return undefined;
  const body: PreparedBody = { kind: 'prepared', actionPlacement: source.type === 'saved_file' ? 'header' : 'footer', mount(element, actions, headerStatus) {
    return records ? mountRecordsTable(element, records) : mountPrepared(element, actions, source, onClose, headerStatus);
  } };
  mounted.set(selection, { source, body });
  return body;
}
