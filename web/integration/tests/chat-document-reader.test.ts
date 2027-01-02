import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import { registerPanel, type DocumentReaderElement, type PanelElement } from '@es-agentflow/acorn-ui-elements';
import { chatAttachmentPreview, mountSavedFile } from '../src/lib/chat-saved-artifact-files.js';

const disposers: (() => void)[] = [];
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  for (const dispose of disposers.splice(0)) dispose();
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

function mount(name: string, read: (signal: AbortSignal) => Promise<Blob>, saved = false) {
  registerPanel();
  const panel = document.createElement('acorn-panel') as PanelElement;
  panel.label = saved ? 'Report' : name;
  const body = document.createElement('div'), actions = document.createElement('div');
  panel.append(body, actions);
  document.body.append(panel);
  const attachment = chatAttachmentPreview({ id: 'file', key: 'revision', name }, read);
  if (attachment.status !== 'ready' || attachment.body.kind !== 'prepared') throw Error('Expected a prepared preview');
  const dispose = saved ? mountSavedFile(body, actions, {
    id: 'revision', type: 'saved_file', title: 'Report', generating: false, content: { file_id: 'file', name },
    download: (_, signal) => read(signal),
  }) : attachment.body.mount(body, actions);
  disposers.push(dispose);
  expect(body.querySelector('acorn-file-preview')).toBeNull();
  return { reader: body.querySelector<DocumentReaderElement>('acorn-document-reader')!, download: actions.querySelector('button')! };
}

function file(text: string) {
  return Object.assign(new Blob([text], { type: 'text/plain' }), { text: async () => text });
}

test('chat uses the panel title and retries the current attachment without losing download ownership', async () => {
  const read = vi.fn().mockRejectedValueOnce(new Error('Unavailable')).mockResolvedValue(file('### Notes'));
  const { reader, download } = mount('Release.md', read);
  expect(reader.variant).toBe('full');
  expect(reader.value?.state).toBe('loading');
  expect(download.disabled).toBe(true);
  await vi.waitFor(() => expect(reader.value?.state).toBe('error'));
  reader.querySelector<HTMLButtonElement>('[data-acorn-inline-alert-actions] button')!.click();
  await vi.waitFor(() => expect(reader.value?.content?.kind).toBe('markdown'));
  expect(reader.querySelector('acorn-markdown')?.textContent).toContain('Notes');
  expect(read).toHaveBeenCalledTimes(2);
  expect(download.disabled).toBe(false);
});

test('saved CSV files retain a filename and prepared cells in the compact reader', async () => {
  const { reader } = mount('Report.csv', async () => file('Project,Status\nLaunch,Ready'), true);
  expect(reader.variant).toBe('compact');
  await vi.waitFor(() => expect(reader.value?.content?.kind).toBe('table'));
  expect(reader.querySelector('[data-document-identity]')?.textContent).toBe('Report.csv');
  expect(reader.value?.content).toMatchObject({ table: { rows: [{ cells: ['Launch', 'Ready'] }] } });
});

test('a closed attachment ignores a late read and retires its active value', async () => {
  let finish!: (file: Blob) => void;
  const pending = new Promise<Blob>(resolve => { finish = resolve; });
  const { reader, download } = mount('Draft.txt', () => pending);
  disposers.pop()!();
  finish(file('Earlier file'));
  await pending;
  await Promise.resolve();
  expect(reader.value).toBeNull();
  expect(download.disabled).toBe(true);
});

test('zero-byte files retain the original download and display the empty state before parsing', async () => {
  const { reader, download } = mount('Empty.csv', async () => file(''), true);
  await vi.waitFor(() => expect(reader.value?.state).toBe('empty'));
  expect(reader.querySelector('acorn-empty-state')?.hidden).toBe(false);
  expect(download.disabled).toBe(false);
});
