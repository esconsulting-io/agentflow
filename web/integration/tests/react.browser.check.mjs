import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { test, expect } from '@playwright/test';

let files;
test.beforeAll(async () => {
  const result = await build({
    stdin: {
      resolveDir: fileURLToPath(new URL('../..', import.meta.url)),
      loader: 'jsx',
      contents: `
        import React, { createContext, useContext, createRef, StrictMode } from 'react';
        import { createRoot } from 'react-dom/client';
        import { AgentFlowConversation, ChatSurface } from './dist/elements/integration/react.js';
        import '@es-agentflow/acorn-ui-elements/styles.css';
        import './dist/elements/integration/styles.css';

        const root = createRoot(document.querySelector('main'));
        const Host = createContext('missing');
        const agent = { id: 'a', name: 'Assistant' };
        const summary = id => ({ id, title: 'Chat ' + id, agentId: 'a', agentName: agent.name, canSend: true, active: false });
        const artifact = { id: 'report', type: 'host_report', title: 'Project report', state: 'ready' };
        const draft = { id: 'questions', type: 'evaluation_question_set', title: 'Check knowledge', state: 'ready',
          questionSetDraft: { name: 'Check knowledge', eval_environment: null, questions: [] } };
        const entries = id => [
          { id: 'question', kind: 'user', text: 'Show results', status: 'completed' },
          { id: 'answer', kind: 'assistant', text: 'Response ' + id, status: 'completed', artifacts: [id === 'draft' ? draft : artifact] },
        ];
        const events = window.events = [];
        const handle = window.handle = createRef();
        const repository = {
          key: 'host', questionSets: {},
          async renameConversation(id, title) { events.push('renamed:' + id + ':' + title); },
          async list(signal, cursor, options) {
            events.push(options?.history === false ? 'agents' : 'history');
            return { conversations: options?.history === false ? [] : [summary('one')], agent, nextCursor: null };
          },
          async load(id, signal) {
            if (id === 'pending') return new Promise(resolve => {
              events.push('loading');
              signal.addEventListener('abort', () => { events.push('aborted'); resolve({conversation:summary(id),entries:[]}); });
            });
            return { conversation: summary(id), entries: entries(id) };
          },
          async send(id, text, options, publish) {
            events.push('sent:' + text);
            options.onAccepted?.();
            publish({ id: 'next', kind: 'assistant', status: 'pending', text: 'In progress' });
            await new Promise(resolve => { window.finish = resolve; });
            return { conversation: summary(id), entries: [...entries(id), { id: 'next', kind: 'assistant', text: 'Finished', status: 'completed' }] };
          },
          async artifact() { return { ...artifact, content: 'Details', generating: false }; },
          retire() {},
        };
        const renderers = {
          host_report({artifact, close, signal}) {
            React.useEffect(() => {
              signal.addEventListener('abort', () => events.push('closed'));
            }, [signal]);
            return <button onClick={close}>{useContext(Host)} {artifact.content}</button>;
          },
        };
        const Panel = React.forwardRef(function Panel({ draft, onTitleChange }, ref) {
          React.useImperativeHandle(ref, () => ({
            requiresLeaveGuard: true,
            requestLeave: proceed => { events.push('guarded'); window.confirmLeave = proceed; },
          }));
          return <button onClick={() => onTitleChange('Renamed')}>Edit {draft.name}</button>;
        });
        function Footer() {
          return <button onClick={() => events.push('opened')}>{useContext(Host)} resources</button>;
        }
        window.show = (mode, id, source = repository) => root.render(<StrictMode><Host.Provider value="Provider">
          {mode === 'recorded'
            ? <ChatSurface recorded={{...summary(id), entries: entries(id)}} canOpenArtifacts
                onArtifact={ref => events.push(ref.id)} reviews={{ question: <button>Review message</button> }}/>
            : <AgentFlowConversation ref={handle} repository={source} mode={mode} conversationId={id}
                actions={<button>Help</button>} welcomeFooter={<Footer />} welcome={{ heading: 'Start here' }}
                onReady={() => events.push('ready')} onConversationChange={id => events.push('selected:' + id)}
                artifactRenderers={renderers} questionSetRenderer={Panel} questionSets={{}}/>}
        </Host.Provider></StrictMode>);
        window.replaceRepository = () => window.show('conversation', 'one', {
          ...repository,
          async load() { return { conversation: summary('one'), entries: entries('replacement') }; },
        });
        window.dispose = () => root.unmount();
      `,
    },
    metafile: true,
    bundle: true, write: false, outdir: 'dist', format: 'esm',
    loader: { '.woff2': 'dataurl', '.svg': 'dataurl' },
  });
  const vueModules = Object.keys(result.metafile.inputs).filter(path => /(?:^|\/)(?:@vue|vue|acorn-ui-vue|packages\/vue)\/|\.vue$/.test(path));
  expect(vueModules).toEqual([]);
  files = result.outputFiles;
});

test.beforeEach(async ({ page }) => {
  page.on('console', msg => { if (msg.type() === 'error') throw new Error(msg.text()); });
  page.on('pageerror', error => { throw error; });
  await page.route('http://localhost/**', route => {
    const file = files.find(item => item.path.endsWith(new URL(route.request().url()).pathname));
    if (file) return route.fulfill({ body: file.text, contentType: file.path.endsWith('.css') ? 'text/css' : 'text/javascript' });
    return route.fulfill({ contentType: 'text/html', body: '<link rel="stylesheet" href="/stdin.css"><main style="height:600px"></main><script type="module" src="/stdin.js"></script>' });
  });
  await page.goto('http://localhost/');
});

test('saved chat, custom React artifact, send, switch and dispose', async ({ page }) => {
  await page.evaluate(() => globalThis.show('conversation', 'one'));
  await expect(page.getByText('Response one')).toBeVisible();
  await page.getByText('Project report').first().click();
  await page.getByRole('button', { name: 'Provider Details' }).click({ timeout: 4000 });
  await expect.poll(() => page.evaluate(() => globalThis.events)).toContain('closed');
  await page.evaluate(() => globalThis.handle.current.focus());
  const editor = page.locator('[contenteditable=true]').first();
  await expect(editor).toBeFocused();
  await editor.fill('Follow up');
  await editor.press('Enter');
  await expect(page.getByText('In progress')).toBeVisible();
  await page.evaluate(() => globalThis.finish());
  await expect(page.getByText('Finished')).toBeVisible();
  await page.evaluate(() => globalThis.show('conversation', 'pending'));
  await expect.poll(() => page.evaluate(() => globalThis.events)).toContain('loading');
  await page.evaluate(() => globalThis.show('conversation', 'two'));
  await expect(page.getByText('Response two')).toBeVisible();
  expect(await page.evaluate(() => globalThis.events)).toEqual(expect.arrayContaining(['ready', 'sent:Follow up', 'aborted']));
  await page.evaluate(() => globalThis.handle.current.requestLeave(globalThis.dispose));
  await expect(page.locator('main')).toBeEmpty();
});

test('welcome and header slots retain host context and follow the active conversation', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 720 });
  await page.evaluate(() => globalThis.show('focused'));
  await expect(page.getByText('Start here')).toBeVisible();
  const help = page.getByRole('button', { name: 'Help', exact: true });
  const footer = page.getByRole('button', { name: 'Provider resources' });
  await expect(help).toBeVisible();
  await expect(footer).toBeVisible();
  await footer.press('Enter');
  expect(await page.evaluate(() => globalThis.events)).toContain('opened');
  const editor = page.locator('[contenteditable=true]').first();
  await editor.fill('Check deadlines');
  await editor.press('Enter');
  await expect(footer).toHaveCount(0);
  await expect(help).toBeVisible();
  await page.evaluate(() => globalThis.dispose());
  await expect(help).toHaveCount(0);
});

test('focused, workspace and inbox use their own navigation behavior', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 720 });
  await page.evaluate(() => globalThis.show('focused'));
  await expect(page.locator('acorn-composer')).toBeVisible();
  await expect.poll(() => page.evaluate(() => globalThis.events)).toContain('agents');
  expect(await page.evaluate(() => globalThis.events)).not.toContain('history');
  await page.evaluate(() => globalThis.show('workspace'));
  await expect(page.getByText('Response one')).toBeVisible();
  await page.evaluate(() => globalThis.show('inbox'));
  await expect(page.getByText('Response one')).toHaveCount(0);
  await page.getByText('Chat one').first().click({ timeout: 4000 });
  await expect(page.getByText('Response one')).toBeVisible();
  await expect.poll(() => page.evaluate(() => globalThis.events)).toContain('selected:one');
  expect(await page.evaluate(() => globalThis.document.body.scrollWidth <= globalThis.innerWidth)).toBe(true);
});

test('recorded chat projects host reviews and reports artifact requests', async ({ page }) => {
  await page.evaluate(() => globalThis.show('recorded', 'one'));
  await expect(page.getByText('Response one')).toBeVisible();
  await expect(page.getByText('Review message')).toBeVisible();
  await page.getByText('Project report').first().click({ timeout: 4000 });
  await expect.poll(() => page.evaluate(() => globalThis.events)).toContain('report');
  await expect(page.locator('acorn-composer')).toHaveCount(0);
});

test('question set panel can rename the artifact and guard navigation', async ({ page }) => {
  await page.evaluate(() => globalThis.show('conversation', 'draft'));
  await page.getByText('Check knowledge').first().click({ timeout: 5000 });
  await page.getByRole('button', { name: 'Edit Check knowledge' }).click({ timeout: 5000 });
  await expect(page.getByText('Renamed')).toBeVisible();
  expect(await page.evaluate(() => globalThis.handle.current.requiresLeaveGuard)).toBe(true);
  await page.evaluate(() => globalThis.handle.current.requestLeave(globalThis.dispose));
  await expect(page.getByText('Renamed')).toBeVisible();
  expect(await page.evaluate(() => globalThis.events)).toContain('guarded');
  await page.evaluate(() => globalThis.confirmLeave());
  await expect(page.locator('main')).toBeEmpty();
});

test('parent rerenders preserve the draft and a new repository clears the previous session', async ({ page }) => {
  await page.evaluate(() => globalThis.show('conversation', 'one'));
  await expect(page.getByText('Response one')).toBeVisible();
  const editor = page.locator('[contenteditable=true]').first();
  await editor.fill('Private draft');
  await page.evaluate(() => globalThis.show('conversation', 'one'));
  await expect(editor).toHaveText('Private draft');
  await page.evaluate(() => globalThis.replaceRepository());
  await expect(page.getByText('Response replacement')).toBeVisible();
  await expect(page.getByText('Response one')).toHaveCount(0);
  await expect(editor).not.toHaveText('Private draft');
});

test('React dialogs save a rename and allow cancelling or confirming draft loss', async ({ page }) => {
  page.setDefaultTimeout(5000);
  await page.evaluate(() => globalThis.show('conversation', 'one'));
  await expect(page.getByText('Response one')).toBeVisible();
  await page.getByRole('button', { name: 'Conversation actions' }).click();
  await page.getByRole('menuitem', { name: 'Rename conversation' }).click();
  const name = page.getByRole('textbox', { name: 'Conversation name' });
  await name.fill('Operations');
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => page.evaluate(() => globalThis.events)).toContain('renamed:one:Operations');
  const editor = page.locator('[contenteditable=true]').first();
  await editor.fill('Keep this draft');
  await page.evaluate(() => globalThis.handle.current.requestLeave(globalThis.dispose));
  await page.getByRole('button', { name: 'Keep chatting' }).click();
  await expect(editor).toHaveText('Keep this draft');
  await page.evaluate(() => globalThis.handle.current.requestLeave(globalThis.dispose));
  await page.getByRole('button', { name: 'Discard drafts and leave' }).click();
  await expect(page.locator('main')).toBeEmpty();
});
