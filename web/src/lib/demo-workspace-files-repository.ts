import {
  FilesSessionChangedError,
  FilesWriteError,
  workspaceFileTypes,
  workspaceFilesPageSize,
  type FilesQuery,
  type WorkspaceFile,
  type WorkspaceFileDetail,
  type WorkspaceFileIdentity,
  type WorkspaceFilesRepository,
} from './workspace-files.ts';

interface StoredFile {
  file: WorkspaceFile;
  text: string | null;
  bytes: Uint8Array;
}

const encoder = new TextEncoder();
const maxUploadBytes = 10 * 1024 * 1024;
const maxUploadFiles = 10;

function seedFiles(): StoredFile[] {
  const onboarding = '# Customer onboarding guide\n\nConfirm account ownership, enable initial agents, and schedule a kickoff review.';
  const checklist = 'stage,owner,status\nReview,Avery,Ready\nDraft,Morgan,In progress\nVerify,Sam,Pending';
  const notes = 'Launch readiness notes\n\n- Verify support escalation hours\n- Confirm knowledge base indexing\n- Share final checklist with team';
  return [
    {
      file: {
        id: 'demo-file-onboarding',
        name: 'customer-onboarding.md',
        type: '.md',
        size: encoder.encode(onboarding).byteLength,
        uploadedAt: '2026-11-18T14:20:00Z',
        processing: 'ready',
        error: null,
        truncated: false,
      },
      text: onboarding,
      bytes: encoder.encode(onboarding),
    },
    {
      file: {
        id: 'demo-file-checklist',
        name: 'launch-checklist.csv',
        type: '.csv',
        size: encoder.encode(checklist).byteLength,
        uploadedAt: '2026-11-19T09:15:00Z',
        processing: 'ready',
        error: null,
        truncated: false,
      },
      text: checklist,
      bytes: encoder.encode(checklist),
    },
    {
      file: {
        id: 'demo-file-notes',
        name: 'readiness-notes.txt',
        type: '.txt',
        size: encoder.encode(notes).byteLength,
        uploadedAt: '2026-11-20T16:45:00Z',
        processing: 'ready',
        error: null,
        truncated: false,
      },
      text: notes,
      bytes: encoder.encode(notes),
    },
  ];
}

function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.');
  return dot > 0 ? name.slice(dot).toLowerCase() : '';
}

function matchesSize(size: number, bucket: FilesQuery['size']): boolean {
  if (bucket === 'small') return size < 100 * 1024;
  if (bucket === 'medium') return size >= 100 * 1024 && size <= 5 * 1024 * 1024;
  if (bucket === 'large') return size > 5 * 1024 * 1024;
  return true;
}

export function createDemoWorkspaceFilesRepository(contextKey: string): WorkspaceFilesRepository {
  let alive = true;
  let sequence = 0;
  const seeded = seedFiles();
  const order: string[] = seeded.map(entry => entry.file.id);
  const store = new Map<string, StoredFile>(seeded.map(entry => [entry.file.id, entry]));

  function ensureAlive(signal: AbortSignal) {
    if (!alive) throw new FilesSessionChangedError();
    signal.throwIfAborted();
  }

  return {
    key: `demo-files:${contextKey}`,
    async list(query, signal) {
      ensureAlive(signal);
      const needle = query.query.trim().toLocaleLowerCase();
      const offset = Math.max(0, Number.isSafeInteger(query.offset) ? query.offset : 0);
      const filtered = order
        .map(id => store.get(id))
        .filter((entry): entry is StoredFile => Boolean(entry))
        .map(entry => ({ ...entry.file }))
        .filter(file =>
          (!needle || file.name.toLocaleLowerCase().includes(needle)) &&
          (!query.type || file.type === query.type) &&
          matchesSize(file.size, query.size));
      const slice = filtered.slice(offset, offset + workspaceFilesPageSize);
      return { files: slice, total: filtered.length, offset };
    },
    async read(id, signal): Promise<WorkspaceFileDetail | null> {
      ensureAlive(signal);
      const entry = store.get(id);
      return entry ? { file: { ...entry.file }, text: entry.text } : null;
    },
    async download(file, signal) {
      ensureAlive(signal);
      const entry = store.get(file.id);
      if (!entry || entry.file.name !== file.name || entry.file.size !== file.size) {
        throw new FilesWriteError('rejected');
      }
      return new Uint8Array(entry.bytes);
    },
    async policy(signal) {
      ensureAlive(signal);
      return { maxBytes: maxUploadBytes, maxFiles: maxUploadFiles };
    },
    async inspect(id, signal): Promise<WorkspaceFileIdentity | null> {
      ensureAlive(signal);
      const entry = store.get(id);
      if (!entry) return null;
      const { name, type, size } = entry.file;
      return { id, name, type, size };
    },
    async upload(file, signal) {
      ensureAlive(signal);
      const type = extensionOf(file.name);
      if (!workspaceFileTypes.some(allowed => allowed === type) || file.size > maxUploadBytes) {
        throw new FilesWriteError('rejected');
      }
      const buffer = new Uint8Array(await file.arrayBuffer());
      ensureAlive(signal);
      if (buffer.byteLength > maxUploadBytes) throw new FilesWriteError('rejected');
      const id = `demo-file-upload-${++sequence}`;
      const text = ['.txt', '.md', '.csv', '.json', '.html', '.vtt'].includes(type)
        ? new TextDecoder().decode(buffer)
        : null;
      const created: WorkspaceFile = {
        id,
        name: file.name,
        type,
        size: buffer.byteLength,
        uploadedAt: new Date().toISOString(),
        processing: 'ready',
        error: null,
        truncated: false,
      };
      store.set(id, { file: created, text, bytes: buffer });
      order.unshift(id);
      return { ...created };
    },
    async remove(file, signal) {
      ensureAlive(signal);
      const entry = store.get(file.id);
      if (!entry) return;
      if (entry.file.name !== file.name || entry.file.size !== file.size) {
        throw new FilesWriteError('rejected');
      }
      store.delete(file.id);
      const index = order.indexOf(file.id);
      if (index >= 0) order.splice(index, 1);
    },
    retire() {
      alive = false;
    },
  };
}
