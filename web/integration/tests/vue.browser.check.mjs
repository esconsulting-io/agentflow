import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { test, expect } from '@playwright/test';

async function mountVue(page, contents) {
  const { outputFiles } = await build({
    stdin: {
      resolveDir: fileURLToPath(new URL('../..', import.meta.url)),
      contents,
    },
    bundle: true, write: false, outdir: 'dist', format: 'esm',
    loader: { '.woff2': 'dataurl', '.svg': 'dataurl' },
  });
  page.on('pageerror', error => { throw error; });
  await page.route('http://localhost/**', route => {
    const file = outputFiles.find(item => item.path.endsWith(new URL(route.request().url()).pathname));
    if (file) return route.fulfill({ body: file.text, contentType: file.path.endsWith('.css') ? 'text/css' : 'text/javascript' });
    return route.fulfill({ contentType: 'text/html', body: '<link rel="stylesheet" href="/stdin.css"><main style="height:600px"></main><script type="module" src="/stdin.js"></script>' });
  });
  await page.goto('http://localhost/');
}

test('Vue ChatSurface preserves the inbox presentation requested by the host', async ({ page }) => {
  await mountVue(page, `
    import { createApp } from 'vue';
    import { ChatSurface } from './dist/elements/integration/index.js';
    const surface = createApp(ChatSurface).mount('main');
    const state = { scopeKey: 'host', items: [], sessions: [], activeId: null, listTitle: 'Inbox' };
    surface.mountLive(state, () => {}, { presentation: 'inbox' });
  `);
  await expect(page.locator('acorn-conversation-list[data-acorn-chat-inbox]')).toBeAttached();
});

test('Vue conversation slots update without replacing the draft', async ({ page }) => {
  await mountVue(page, `
    import { createApp, h, ref } from 'vue';
    import { AgentFlowConversation } from './dist/elements/integration/index.js';
    import '@es-agentflow/acorn-ui-elements/styles.css';
    import './dist/elements/integration/styles.css';
    const repository = {
      key: 'host',
      async list() { return { conversations: [], agent: { id: 'a', name: 'Assistant' }, nextCursor: null }; },
    };
    const visible = ref(true);
    const hideHeader = ref(false);
    const app = createApp(() => h(AgentFlowConversation, {
      repository, mode: 'focused', hideHeader: hideHeader.value, welcome: { heading: 'Start here' },
    }, {
      actions: () => h('button', { onClick: () => visible.value = !visible.value }, 'Toggle resources'),
      'welcome-footer': () => visible.value && h('section', Array.from({ length: 40 }, (_, i) => h('p', 'Resource ' + i))),
    }));
    app.mount('main');
    window.hideHeader = () => { hideHeader.value = true; };
    window.dispose = () => app.unmount();
  `);
  const toggle = page.getByRole('button', { name: 'Toggle resources' });
  const last = page.getByText('Resource 39');
  const editor = page.locator('[contenteditable=true]').first();
  await expect(toggle).toBeVisible();
  await editor.fill('Keep this draft');
  for (const width of [1200, 390]) {
    await page.setViewportSize({ width, height: 720 });
    await expect(last).toBeAttached();
    const composer = await page.locator('acorn-composer').boundingBox();
    const footer = await page.locator('.acorn-chat-workflow__welcome-footer').boundingBox();
    expect(footer.y).toBeGreaterThan(composer.y + composer.height);
    expect(footer.width).toBeCloseTo(composer.width, 0);
    expect(footer.x).toBeCloseTo(composer.x, 0);
    await last.scrollIntoViewIfNeeded();
    await expect(last).toBeInViewport();
    await toggle.press('Enter');
    await expect(last).toHaveCount(0);
    await expect(editor).toHaveText('Keep this draft');
    await expect(editor).toBeInViewport();
    await toggle.click();
  }
  await page.evaluate(() => window.hideHeader());
  await expect(toggle).toHaveCount(0);
  await expect(last).toBeAttached();
  await page.evaluate(() => window.dispose());
  await expect(last).toHaveCount(0);
});
