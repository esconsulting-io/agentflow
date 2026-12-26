import { grantAccessToken } from './auth0-fixture';
import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const views = {
  event_schedule: 'Design review', meeting_agenda: 'Design review', invitation_draft: 'Review the prototype.',
  message_draft: 'Please review the updated mockups.', message_history: 'The prototype is ready.',
  work_item_draft: 'Review prototype', work_board: 'Review prototype', record_review: 'Central',
  change_results: 'Missing owner', entity_brief: '12 sessions',
  automation_outline: 'Summarize weekly changes',
  vote_summary: 'Fewer assumptions', record_list: 'Prototype', news_digest: 'New studio opens',
};

const cases = [
  ...['single', 'multiple', 'empty'].map(sample => ({ type: 'data_dictionary', sample })),
  ...Object.entries(views).map(([type, sample]) => ({ type, sample })),
  ...['single', 'multiple', 'empty'].map(sample => ({ type: 'action_list', sample })),
];

for (const { type, sample } of cases) {
  test('saved chat renders the packaged ' + type + ' view in Acorn (' + sample + ')', async ({ context, page }) => {
    const wire = sdkChatApi();
    const path = '../agentflow_core/bundled/artifacts/' + type;
    const mdx_source = await readFile(path + '/VIEW.a2mdx', 'utf8');
    const example_data = JSON.parse(await readFile(path + '/EXAMPLE.json', 'utf8'));
    if (type === 'action_list') {
      if (sample === 'multiple') example_data.rows.push({ action: 'Share results', reason: 'The sponsor needs an update' });
      if (sample === 'empty') example_data.rows = [];
    }
    if (type === 'data_dictionary') {
      if (sample === 'empty') example_data.rows = [];
      if (sample === 'multiple') {
        example_data.rows.push(...['Account', 'Region', 'Date', 'Channel', 'Customer'].map(name =>
          ({ name, kind: 'Dimension', definition: name === 'Region' ? 'Assigned territory' : name + ' on the order' })));
      }
    }
    wire.artifactTypes.set(type, 'inline');
    wire.artifactViews.set(type, { mdx_source, example_data });
    const id = 'art_snapshot';
    wire.artifacts.set(id, {
      id, conversation_id: savedChatId, artifact_type: type, content: example_data, state: { stream_status: 'complete' },
    });
    wire.messages.set(savedChatId, [
      { id: 'request', role: 'user', content: 'Show me the ' + type.replaceAll('_', ' ') + '.' },
      { id: 'response', role: 'assistant', content: '<artifact-marker id="' + id + '" type="' + type + '" stream_status="complete" />' },
    ]);
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await waitForChatComposer(page);
      const view = page.locator('[data-acorn-chat-inline-media]');
      if (type === 'data_dictionary') {
        await expect(view.getByRole('heading', { name: 'Sales model' })).toBeVisible();
        if (sample !== 'multiple') {
          await expect(view.getByRole('table')).toHaveCount(0);
          await expect(view.getByText(sample === 'single' ? 'Sum of order values' : 'No fields available.')).toBeVisible();
          return;
        }
        const search = view.getByRole('searchbox', { name: 'Search fields' });
        await search.fill('territory');
        await expect(view.locator('tbody h4')).toHaveText(['Region']);
        await search.fill('unmatched');
        await expect(view.locator('p', { hasText: 'No matching fields' })).toBeVisible();
        await view.getByRole('button', { name: 'Clear search' }).click();
        await expect(view.locator('tbody h4')).toHaveCount(6);
        await view.getByRole('button', { name: /Field/i }).first().click();
        await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
        await expect(view.locator('tbody h4').first()).toHaveText('Account');
        return;
      }
      if (type === 'action_list') {
        await expect(view.getByRole('heading', { name: 'Recommendations' })).toBeVisible();
        const items = view.getByRole('listitem');
        await expect(items).toHaveCount(example_data.rows.length);
        for (const [index, row] of example_data.rows.entries()) {
          const item = items.nth(index);
          await expect(item.getByRole('heading', { name: row.action })).toBeVisible();
          await expect(item.getByText(row.reason)).toBeVisible();
          await expect(item.getByText(String(index + 1) + '.', { exact: true })).toHaveCount(sample === 'multiple' ? 1 : 0);
        }
        if (sample === 'empty') await expect(view.getByText('No recommendations yet.')).toBeVisible();
        return;
      }
      await expect(view.getByText(sample, { exact: false }).first()).toBeVisible({ timeout: 5000 });
      await expect(view.getByRole('alert')).toHaveCount(0);
      await expect(view.locator('[data-acorn-renderer-node]').first()).toBeVisible();
    } finally {
      await close();
    }
  });
}

test('saved agent draft shows the reviewed definition and distinguishes omitted resources from none', async ({ context, page }) => {
  const wire = sdkChatApi();
  const id = 'art_agent';
  wire.artifactTypes.set('draft_agent', 'panel');
  wire.artifacts.set(id, {
    id, conversation_id: savedChatId, artifact_type: 'draft_agent', preview: { title: 'Repo Guide' },
    content: { definition: {
      name: 'RepoGuide', label: 'Repo Guide', description: 'Explain how a repository works.',
      llm_config: { model: 'gpt-5.4-mini' }, tool_ids: ['read_wiki_structure'], skill_ids: [],
    } },
    state: { stream_status: 'complete', created: true, agent_id: 'saved-agent' },
  });
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Draft a repository guide.' },
    { id: 'response', role: 'assistant', content: `<artifact-marker id="${id}" type="draft_agent" title="Repo Guide" stream_status="complete" />` },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    await page.getByRole('button', { name: 'Open Repo Guide', exact: true }).press('Enter');
    const panel = page.locator('acorn-panel[data-acorn-chat-artifact]').filter({ visible: true });
    await expect(panel.getByText('Created', { exact: true })).toBeVisible();
    await expect(panel.getByText('Explain how a repository works.', { exact: true })).toBeVisible();
    await expect(panel.locator('dd')).toContainText(['1']);
    await expect(panel.getByText(/^(Skills|Guardrails)$/)).toHaveCount(0);
    await expect(panel.locator('[slot="header"] acorn-badge')).toHaveText('Created');
    await panel.locator('summary', { hasText: 'Full definition' }).press('Enter');
    await expect(panel.locator('acorn-code-viewer')).toBeVisible();
    await panel.getByRole('button', { name: 'Close artifact', exact: true }).press('Enter');
    await expect(page.getByRole('button', { name: 'Open Repo Guide', exact: true })).toBeFocused();
  } finally {
    await close();
  }
});

test('editing a draft preserves assignments and Create uses the saved revision', async ({ context, page }) => {
  grantAccessToken(context, { scope: 'agentflow:admin' });
  const wire = sdkChatApi();
  const id = 'art_review';
  const draft = {
    id, conversation_id: savedChatId, artifact_type: 'draft_agent', preview: { title: 'Repo Guide' },
    content: { definition: { name: 'RepoGuide', description: 'Read files.', available: false, max_turns: 12, tool_ids: ['read_files'] } },
    content_hash: 'a'.repeat(64), updated_at: '2026-12-24T12:00:00Z', state: { stream_status: 'complete' },
  };
  wire.artifactTypes.set('draft_agent', 'panel');
  wire.artifacts.set(id, draft);
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Draft an agent.' },
    { id: 'response', role: 'assistant', content: `<artifact-marker id="${id}" type="draft_agent" title="Repo Guide" stream_status="complete" />` },
  ]);
  const { close } = await connectLiveChat(context, page, wire, '/chat/conversations?tenant=sdk-tools-a');
  try {
    const writes: unknown[] = [];
    await context.route('**/artifacts/art_review/content', async route => {
      const body = route.request().postDataJSON();
      writes.push(body);
      Object.assign(draft, { content: body.content, content_hash: 'b'.repeat(64) });
      await route.fulfill({ json: draft });
    });
    await context.route('**/agents/from-draft', async route => {
      writes.push(route.request().postDataJSON());
      Object.assign(draft.state, { created: true, agent_id: 'saved' });
      await route.fulfill({ status: 201, json: { resource_type: 'agent', resource_id: 'saved' } });
    });
    await waitForChatComposer(page);
    await page.getByRole('button', { name: 'Open Repo Guide' }).click();
    const panel = page.locator('acorn-panel[data-acorn-chat-artifact]:visible');
    const button = (name: string) => panel.getByRole('button', { name, exact: true });
    await page.setViewportSize({ width: 360, height: 740 });
    const header = panel.locator('[slot="header"]');
    await expect(header.locator('acorn-badge')).toHaveText('Draft');
    await expect.poll(() => header.locator('h3').evaluate(title => title.scrollWidth <= title.clientWidth)).toBe(true);
    await button('Discard draft').click();
    await page.locator('[data-acorn-confirmation-dialog-cancel]:visible').click();
    await button('Edit draft').click();
    await expect(panel.getByRole('switch')).toHaveCount(0);
    await expect(panel.getByLabel('Max turns')).toHaveCount(0);
    await panel.getByLabel('Description').fill('Explain files.');
    await button('Save').click();
    await expect(panel.getByText('Explain files.', { exact: true })).toBeVisible();
    await button('Create').click();
    await expect(panel.getByText('Created', { exact: true })).toBeVisible();
    await expect(button('Discard draft')).toHaveCount(0);
    expect(writes).toEqual([
      { content: { definition: { name: 'RepoGuide', label: null, description: 'Explain files.', available: false, max_turns: 12, tool_ids: ['read_files'] } }, expectedUpdatedAt: draft.updated_at },
      { draft_id: id, expected_content_hash: 'b'.repeat(64) },
    ]);
  } finally {
    await close();
  }
});
