import { notifyArtifactAction, registerButton, registerDocumentReader, renderTablerIcon } from '@es-agentflow/acorn-ui-elements';
import type { ButtonElement, ChatWorkspaceArtifact, DocumentReaderContent, DocumentReaderElement, FilePreviewIdentity, PanelElement } from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, savedArtifactFile } from './chat-artifact-data.js';
import { csvArtifactTable } from './chat-csv-artifact-preview.js';
import { chatFilePreviewKind, chatImagePreviewSource, chatPdfAssetsUrl, isChatCodeFile } from './chat-file-preview-kind.js';
import { readOfficeAttachment } from './chat-office-attachment-preview.js';
import { readFailure, retryRead } from './read-recovery.js';
import type { ChatArtifact } from './live-chat.js';

type AttachmentPreviewIdentity = FilePreviewIdentity & { mimeType?: string };

export function downloadControl(doc: Document, label: string) {
  const control = artifactIconControl(doc, label, 'download');
  control.owner.dataset.acornArtifactExport = '';
  return control;
}

export function artifactIconControl(doc: Document, label: string, name: Parameters<typeof renderTablerIcon>[0]) {
  const owner = doc.createElement('acorn-button') as ButtonElement;
  owner.setAttribute('variant', 'ghost');
  owner.setAttribute('size', 'icon-sm');
  const button = doc.createElement('button');
  button.type = 'button';
  button.title = label;
  button.setAttribute('aria-label', label);
  const icon = renderTablerIcon(name, doc);
  icon.dataset.acornButtonIcon = 'start';
  button.append(icon);
  owner.append(button);
  return { owner, button };
}

export function saveArtifactBlob(blob: Blob, name: string, doc: Document) {
  const url = URL.createObjectURL(blob);
  const link = doc.createElement('a');
  link.href = url;
  link.download = name.replace(/[/\\:*?"<>|]/g, '_');
  doc.body.append(link);
  try { link.click(); }
  finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

export function mountSavedFile(body: HTMLElement, actions: HTMLElement, source: ChatArtifact) {
  const file = savedArtifactFile(source.type, artifactRecord(source.content));
  const identity = { id: file?.id ?? source.id, key: source.id, name: file?.name ?? source.title, mimeType: file?.mime };
  const download = source.download;
  const previewCsv = /\.csv$/i.test(identity.name)
    || /^(?:text|application)\/csv(?:\s*;|$)/i.test(identity.mimeType ?? '');
  return mountDocumentReader(body, actions, identity, {
    read: file && download ? signal => download.call(source, undefined, signal) : undefined,
    saved: true,
    previewCsv,
  });
}

export function chatAttachmentPreview(
  identity: FilePreviewIdentity, read: (signal: AbortSignal) => Promise<Blob>, shouldFocus?: () => boolean, previewCsv = false,
): ChatWorkspaceArtifact {
  return {
    id: identity.key, title: identity.name, status: 'ready',
    body: {
      kind: 'prepared', actionPlacement: 'header',
      mount(body, actions) {
        const unmount = mountDocumentReader(body, actions, identity, { read, previewCsv });
        const panel = body.closest<PanelElement>('acorn-panel');
        const previousDismissLabel = panel?.dismissLabel;
        if (panel) panel.dismissLabel = 'Close file preview';
        if (shouldFocus) {
          const heading = panel?.querySelector<HTMLElement>('[slot="header"] h3');
          queueMicrotask(() => {
            if (shouldFocus()) heading?.focus({ preventScroll: true });
          });
        }
        return () => {
          if (panel && previousDismissLabel !== undefined) panel.dismissLabel = previousDismissLabel;
          unmount();
        };
      },
    },
  };
}

export function mountDocumentReader(
  body: HTMLElement, actions: HTMLElement | null, identity: AttachmentPreviewIdentity,
  { read, saved, previewCsv, variant }: { variant?: DocumentReaderElement["variant"]; read?: (signal: AbortSignal) => Promise<Blob>; saved?: boolean; previewCsv?: boolean },
) {
  registerButton();
  registerDocumentReader();
  const doc = body.ownerDocument, lifetime = new AbortController();
  const reader = doc.createElement('acorn-document-reader') as DocumentReaderElement;
  const fileIdentity = { id: identity.key, name: identity.name };
  const panel = body.closest<PanelElement>('acorn-panel');
  reader.variant = variant ?? (panel?.label === identity.name ? 'full' : 'compact');
  body.classList.add('chat-document-attachment');
  reader.toggleAttribute('data-acorn-saved-file', !!saved);
  body.append(reader);
  function ready(content: DocumentReaderContent) {
    reader.classList.toggle('chat-csv-artifact-preview', content.kind === 'table');
    reader.value = { ...fileIdentity, state: 'ready', content };
  }
  function unsupported(message = 'Download this file to open it.') {
    reader.value = { ...fileIdentity, state: 'unsupported', message };
  }
  const { owner: downloadOwner, button: download } = downloadControl(doc, 'Download file');
  download.disabled = true;
  if (actions) {
    actions.append(downloadOwner);
    actions.hidden = !read;
  }
  let bytes: Blob | undefined;
  let reading = false;
  const signal = lifetime.signal;
  download.addEventListener('click', () => {
    if (bytes && !signal.aborted) {
      saveArtifactBlob(bytes, identity.name, doc);
      notifyArtifactAction(body, 'File download started.');
    }
  }, { signal });

  async function load() {
    if (!read) {
      unsupported('The saved file is unavailable.');
      return;
    }
    if (reading || signal.aborted) return;
    reading = true;
    reader.value = { ...fileIdentity, state: 'loading' };
    try {
      const blob = bytes ?? await retryRead(read, signal);
      if (signal.aborted) return;
      bytes = blob;
      download.disabled = false;
      if (blob.size === 0) {
        reader.value = { ...fileIdentity, state: 'empty' };
        return;
      }
      const kind = chatFilePreviewKind(identity.name, blob.type)
        ?? chatFilePreviewKind(identity.name, identity.mimeType ?? '');
      const image = kind === 'image' ? chatImagePreviewSource(blob, identity.name) : undefined;
      if (image) {
        ready({ kind: 'image', source: image, alt: identity.name });
      } else if (kind === 'pdf') {
        ready({ kind: 'pdf', pdf: { id: fileIdentity.id, label: fileIdentity.name, source: blob, pdfAssetsUrl: chatPdfAssetsUrl } });
      } else if (kind === 'docx' || kind === 'xlsx' || kind === 'xls') {
        const preview = await readOfficeAttachment(kind, blob, signal);
        if (signal.aborted) return;
        if (preview?.kind === 'docx') return ready({ kind: 'html', html: preview.html });
        if (preview?.kind === 'workbook') {
          try {
            return ready({ kind: 'workbook', workbook: { id: fileIdentity.id, label: fileIdentity.name, sheets: preview.sheets } });
          } catch (error) {
            if (!(error instanceof TypeError)) throw error;
          }
        }
        unsupported('Couldn’t preview this file. Download it to open it.');
      } else if ((kind === 'text' || previewCsv && /\.csv$/i.test(identity.name)) && blob.size <= 256 * 1024) {
        const text = await blob.text();
        if (signal.aborted) return;
        if (text.includes('\0')) unsupported();
        else if (previewCsv) ready({ kind: 'table', table: csvArtifactTable(identity, text) });
        else if (isChatCodeFile(identity.name)) ready({ kind: 'code', text, language: identity.name.split('.').pop()?.toLowerCase() });
        else if (/\.(md|markdown)$/i.test(identity.name)) ready({ kind: 'markdown', text });
        else ready({ kind: 'text', text });
      } else unsupported();
    } catch (error) {
      if (signal.aborted) return;
      const file = saved ? 'saved file' : 'attachment';
      const { status } = readFailure(error);
      if (!bytes && status !== undefined && [401, 403, 404, 410].includes(status)) {
        reader.value = { ...fileIdentity, state: 'unavailable', message: status === 403 ? 'You don’t have access to this file.' : 'Ask the owner for a new copy.' };
      } else {
        reader.value = {
          ...fileIdentity, state: 'error', onRetry: () => void load(),
          message: bytes ? 'Couldn’t preview the file.' : `Couldn’t load the ${file}.`,
        };
      }
    } finally {
      reading = false;
    }
  }
  void load();
  return () => {
    lifetime.abort();
    reader.value = null;
    body.classList.remove('chat-document-attachment');
  };
}
