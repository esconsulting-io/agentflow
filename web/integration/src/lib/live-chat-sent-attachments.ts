import { resolveFileType } from '@es-agentflow/acorn-ui-core';
import type { ChatWorkspaceArtifact } from '@es-agentflow/acorn-ui-elements';
import { chatAttachmentPreview } from './chat-saved-artifact-files.js';
import { chatImagePreviewMime, chatImagePreviewSource } from './chat-file-preview-kind.js';
import { createSavedCsvFiles, savedCsvRowId } from './chat-saved-csv-files.js';
import type { ChatEntry, ChatMessageAttachment, ChatRepository, LiveChatConversation } from './live-chat.js';

const occurrence = (conversationId: string, messageId: string, file: ChatMessageAttachment) =>
  JSON.stringify([conversationId, messageId, file.id, file.name, file.mimeType, file.sizeBytes]);
const isImage = (file: ChatMessageAttachment) => resolveFileType(file.name, file.mimeType).family === 'image';

const fileBadges: Readonly<Record<string, string>> = {
  pdf: 'PDF', doc: 'DOC', docx: 'DOC', rtf: 'RTF', pages: 'DOC',
  txt: 'TXT', md: 'MD', rst: 'TXT', log: 'LOG', mdx: 'MDX', markdown: 'MD',
  csv: 'CSV', tsv: 'TSV', xls: 'XLS', xlsx: 'XLS', numbers: 'NUM',
  ppt: 'PPT', pptx: 'PPT', powerpoint: 'PPT', key: 'KEY', keynote: 'KEY',
  bmp: 'BMP', tif: 'TIFF', tiff: 'TIFF', ico: 'ICO',
  mp4: 'MP4', mov: 'MOV', avi: 'AVI', mkv: 'MKV', webm: 'WEBM',
  mp3: 'MP3', wav: 'WAV', m4a: 'M4A', ogg: 'OGG', flac: 'FLAC',
  zip: 'ZIP', rar: 'RAR', tar: 'TAR', gz: 'GZ', '7z': '7Z', tgz: 'TGZ',
  js: 'JS', jsx: 'JSX', ts: 'TS', tsx: 'TSX', py: 'PY', rb: 'RB', java: 'JAVA', go: 'GO',
  rs: 'RS', php: 'PHP', c: 'C', cpp: 'CPP', cs: 'CS', swift: 'SWFT', kt: 'KT',
  sh: 'SH', bash: 'SH', fish: 'SH', zsh: 'SH', sql: 'SQL', vue: 'VUE', h: 'H', hpp: 'HPP', r: 'R', scala: 'SCAL',
  json: 'JSON', jsonc: 'JSON', yaml: 'YAML', yml: 'YAML', toml: 'TOML', env: 'ENV',
  ini: 'INI', cfg: 'INI', conf: 'INI', eml: 'EML',
  html: 'HTML', htm: 'HTML', xhtml: 'HTML', xml: 'XML', css: 'CSS', scss: 'SCSS', less: 'LESS',
  ttf: 'FONT', otf: 'FONT', woff: 'FONT', woff2: 'FONT',
};

function fileBadge(file: ChatMessageAttachment) {
  const extension = file.name.toLowerCase().endsWith('.tar.gz') ? 'tgz' : resolveFileType(file.name).type;
  if (Object.hasOwn(fileBadges, extension)) return fileBadges[extension];
  const type = resolveFileType('', file.mimeType).type;
  return Object.hasOwn(fileBadges, type) ? fileBadges[type] : 'FILE';
}

export function createSentChatAttachments(repository: ChatRepository, signal: AbortSignal, changed: () => void) {
  const download = repository.files?.downloadFromMessage?.bind(repository.files);
  const savedCsv = createSavedCsvFiles(repository, signal, changed);
  let active: LiveChatConversation | null = null;
  let thumbnailLifetime: AbortController | undefined;
  let thumbnailSignal = signal;
  const thumbnails = new Map<string, { conversationId: string; image?: Blob; bytes: number }>();
  const maxThumbnails = 100;
  const maxThumbnailBytes = 25 * 1024 * 1024;
  let totalBytes = 0;
  let selected: { key: string; preview: ChatWorkspaceArtifact; opener?: HTMLElement } | undefined;

  function removeThumbnail(key: string) {
    const existing = thumbnails.get(key);
    if (!existing) return;
    totalBytes = Math.max(0, totalBytes - existing.bytes);
    thumbnails.delete(key);
  }

  function clearThumbnails() {
    thumbnails.clear();
    totalBytes = 0;
  }

  signal.addEventListener('abort', clearThumbnails, { once: true });

  function rememberThumbnail(key: string, entry: { conversationId: string; image?: Blob; bytes: number }) {
    removeThumbnail(key);
    thumbnails.set(key, entry);
    totalBytes += entry.bytes;
    while (thumbnails.size > maxThumbnails || totalBytes > maxThumbnailBytes) {
      const oldest = thumbnails.keys().next().value;
      if (oldest === undefined || oldest === key) break;
      removeThumbnail(oldest);
    }
  }

  function sync(conversation: LiveChatConversation | null) {
    savedCsv.sync(conversation);
    if (active !== conversation) {
      active = conversation;
      thumbnailLifetime?.abort();
      thumbnailLifetime = new AbortController();
      thumbnailSignal = AbortSignal.any([signal, thumbnailLifetime.signal]);
      if (!conversation) {
        clearThumbnails();
      } else {
        for (const [key, entry] of thumbnails) {
          if (!entry.image) removeThumbnail(key);
        }
      }
      selected = undefined;
    }
    if (!conversation || signal.aborted) return;
    const current = new Set<string>();
    const reading = thumbnailSignal;
    for (const entry of conversation.entries) {
      for (const file of entry.attachments ?? []) {
        const key = occurrence(conversation.id, entry.id, file);
        current.add(key);
        const existing = thumbnails.get(key);
        if (existing?.image) {
          rememberThumbnail(key, existing);
          continue;
        }
        if (!download || !entry.savedMessage || !isImage(file) || !chatImagePreviewMime(file.name, file.mimeType) || file.localFile || existing) continue;
        const thumbnail: { conversationId: string; image?: Blob; bytes: number } = { conversationId: conversation.id, bytes: 0 };
        rememberThumbnail(key, thumbnail);
        void download(entry.id, file, reading).then(image => {
          if (reading.aborted || thumbnails.get(key) !== thumbnail) return;
          const previewBlob = chatImagePreviewSource(image, file.name);
          if (!previewBlob) {
            removeThumbnail(key);
            return;
          }
          thumbnail.image = previewBlob;
          thumbnail.bytes = previewBlob.size;
          rememberThumbnail(key, thumbnail);
          changed();
        }).catch(() => {
          if (thumbnails.get(key) === thumbnail && !thumbnail.image) removeThumbnail(key);
        });
      }
    }
    for (const file of savedCsv.items(conversation)) current.add(savedCsvRowId(file.id));
    for (const [key, entry] of thumbnails) {
      if (entry.conversationId === conversation.id && !current.has(key)) removeThumbnail(key);
    }
    if (selected && !current.has(selected.key)) selected = undefined;
  }

  function open(conversation: LiveChatConversation, messageId: string, fileId: string, opener?: HTMLElement) {
    const entry = conversation.entries.find(item => item.kind === 'user' && item.id === messageId);
    const file = entry?.attachments?.find(item => item.id === fileId);
    if (active !== conversation || signal.aborted || !file || (!file.localFile && !download)) return false;
    const key = occurrence(conversation.id, messageId, file);
    const identity = { id: file.id, name: file.name, key };
    const read = (attempt: AbortSignal) => {
      if (file.localFile) return Promise.resolve(file.localFile);
      const cached = thumbnails.get(key)?.image;
      if (cached) return Promise.resolve(cached);
      if (download) return download(messageId, file, AbortSignal.any([signal, attempt]));
      return Promise.reject(new Error('The attachment is unavailable.'));
    };
    const preview: ChatWorkspaceArtifact = chatAttachmentPreview(identity, read, () => selected?.preview === preview);
    selected = { key, preview, opener };
    changed();
    return true;
  }

  return {
    sync, open,
    openSavedCsv(conversation: LiveChatConversation, invocationId: string, fileId: string | undefined, opener?: HTMLElement) {
      if (active !== conversation || signal.aborted || !fileId || invocationId !== savedCsvRowId(fileId) || !savedCsv.read) return false;
      const read = savedCsv.read;
      const file = savedCsv.items(conversation).find(item => item.id === fileId);
      if (!file) return false;
      const preview: ChatWorkspaceArtifact = chatAttachmentPreview({ ...file, key: invocationId },
        attempt => read(conversation.id, file, AbortSignal.any([thumbnailSignal, attempt])),
        () => selected?.preview === preview, true);
      selected = { key: invocationId, preview, opener };
      changed();
      return true;
    },
    retrySavedCsv: savedCsv.retry,
    savedCsvNotice: savedCsv.notice,
    savedCsvRows: (conversation: LiveChatConversation) => savedCsv.rows(conversation, selected?.key),
    items(conversation: LiveChatConversation, entry: ChatEntry) {
      return entry.attachments?.map(({ localFile, ...file }) => ({
        id: file.id, name: file.name, mimeType: file.mimeType,
        typeLabel: fileBadge(file),
        image: isImage(file) ? (localFile ? chatImagePreviewSource(localFile, file.name)
          : active === conversation ? thumbnails.get(occurrence(conversation.id, entry.id, file))?.image : undefined) : undefined,
        open: Boolean(localFile || download),
      }));
    },
    preview: (conversation: LiveChatConversation) => active === conversation ? selected?.preview : undefined,
    close(conversation: LiveChatConversation) {
      if (active !== conversation || !selected) return undefined;
      const { opener } = selected;
      selected = undefined;
      changed();
      return { opener };
    },
  };
}
