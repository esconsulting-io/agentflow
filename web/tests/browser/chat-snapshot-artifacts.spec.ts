import { grantAccessToken } from './auth0-fixture';
import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const views = {
  event_schedule: 'Design review', meeting_agenda: 'Sketch the onboarding flow', invitation_draft: 'Review the prototype.',
  message_draft: 'Please review the updated mockups.', message_history: 'The prototype is ready.',
  work_item_draft: 'Review prototype', work_board: 'Review prototype', record_review: 'Central',
  change_results: 'Missing owner',
  automation_outline: 'Summarize weekly changes',
  vote_summary: 'Fewer assumptions', record_list: 'Prototype', news_digest: 'New studio opens',
};

const cases = [
  { type: 'invitation_draft', sample: 'titled' },
  { type: 'meeting_agenda', sample: 'empty' },
  ...['single', 'small', 'multiple', 'empty'].map(sample => ({ type: 'entity_brief', sample })),
  ...['single', 'small', 'multiple', 'empty'].map(sample => ({ type: 'data_dictionary', sample })),
  ...Object.entries(views).map(([type, sample]) => ({ type, sample })),
  ...['single', 'multiple', 'empty'].map(sample => ({ type: 'action_list', sample })),
];

for (const { type, sample } of cases) {
  test('saved chat renders the packaged ' + type + ' view in Acorn (' + sample + ')', async ({ context, page }) => {
    const wire = sdkChatApi();
    const path = '../agentflow_core/bundled/artifacts/' + type;
    const mdx_source = await readFile(path + '/VIEW.a2mdx', 'utf8');
    const example_data = JSON.parse(await readFile(path + '/EXAMPLE.json', 'utf8'));
    if (type === 'meeting_agenda' && sample === 'empty') example_data.events = [];
    if (type === 'invitation_draft' && sample === 'titled') {
      await page.setViewportSize({ width: 320, height: 850 });
      example_data.title = 'Alpine collection design review';
      example_data.recipients = 'Maya Chen';
      for (const key of ['date', 'endDate', 'start', 'end', 'timeZone']) delete example_data[key];
      example_data.when = '15 October 2026, 10–11 UTC';
    }
    if (type === 'entity_brief') {
      if (sample === 'empty') example_data.rows = [];
      if (sample === 'multiple' || sample === 'small') {
        example_data.title = 'Cedar Labs';
        example_data.summary = 'Renewal is due April 18. Usage grew in March, but two support tickets remain open.';
        example_data.rows = [
          { signal: 'Annual contract', value: '$48,000', source: 'Signed agreement' },
          { signal: 'Active seats', value: '84 of 100', source: 'March usage report' },
          { signal: 'Monthly sessions', value: '+16%', source: 'Product analytics' },
          { signal: 'Open tickets', value: 2, source: 'Support queue' },
          { signal: 'Overdue invoices', value: 0, source: 'Billing ledger', source_url: 'https://billing.example/ledger' },
          { signal: 'Next review', value: 'April 8', source: 'Account calendar' },
          { signal: 'Owner', value: 'Maya', source: 'Internal notes', source_url: 'javascript:alert(1)' },
          { signal: 'Plan', value: 'Team', source: 'https://plans.example/team' },
        ];
        if (sample === 'multiple') example_data.rows.push({ signal: 'Region', value: 'West', source: 'CRM' });
      }
    }
    if (type === 'action_list') {
      if (sample === 'multiple') example_data.rows.push({ action: 'Share results', reason: 'The sponsor needs an update' });
      if (sample === 'empty') example_data.rows = [];
    }
    if (type === 'data_dictionary') {
      if (sample === 'empty') example_data.rows = [];
      if (sample === 'multiple' || sample === 'small') {
        const names = ['Account', 'Region', 'Date', 'Channel', 'Customer', 'Currency', 'Order ID'];
        if (sample === 'multiple') names.push('Tax');
        example_data.rows.push(...names.map(name =>
          ({ name, kind: 'Dimension', definition: name === 'Region' ? 'Assigned territory' : name + ' on the order' })));
      }
    }
    const scrollEdges = {
      record_list: ['Prototype', 'September 15'],
      record_review: ['Cedar Health', 'West'],
      change_results: ['West', 'Missing owner'],
    }[type];
    if (scrollEdges) await page.setViewportSize({ width: 375, height: 820 });
    if (type === 'record_review') example_data.rows[0].record = 'Cedar Health';
    if (type === 'record_list') {
      const fields = { Team: 'Engineering', Status: 'In progress', Review: 'September 15' };
      example_data.columns.push(...Object.keys(fields).map(key => ({ key, label: key })));
      Object.assign(example_data.rows[0], fields);
    }
    wire.artifactTypes.set(type, 'inline');
    wire.artifactViews.set(type, { mdx_source, example_data });
    const id = 'art_snapshot';
    wire.artifacts.set(id, {
      ...(type === 'work_board' || type === 'work_item_draft' || (type === 'invitation_draft' && sample === 'titled') ? { updated_at: '2026-12-24T12:00:00Z' } : {}),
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
      if (scrollEdges) {
        const port = view.locator('acorn-table');
        const firstCell = port.getByText(scrollEdges[0], { exact: true });
        await expect(firstCell).toBeInViewport();
        await expect(view.getByRole('button', { name: /^Show all columns/ })).toHaveCount(0);
        await expect(port).toHaveAttribute('data-acorn-table-scroll-fades', 'right');
        await port.evaluate(el => { el.scrollLeft = (el.scrollWidth - el.clientWidth) / 2; });
        await expect(port).toHaveAttribute('data-acorn-table-scroll-fades', 'left right');
        // The available width can change as the surrounding chat finishes layout.
        await expect.poll(() => port.evaluate(el => {
          el.scrollLeft = el.scrollWidth;
          return { remaining: el.scrollWidth - el.clientWidth - el.scrollLeft, fades: el.getAttribute('data-acorn-table-scroll-fades') };
        })).toEqual({ remaining: 0, fades: 'left' });
        if (type === 'record_review') await expect(port.getByText('Central')).toBeInViewport();
        await expect(port.getByText(scrollEdges[1], { exact: true })).toBeInViewport({ ratio: 1 });
        await page.setViewportSize({ width: 1440, height: 900 });
        await port.evaluate(el => { el.scrollLeft = 0; });
        await expect(firstCell).toBeInViewport();
        await expect.poll(() => port.evaluate(el => el.hasAttribute('data-acorn-table-scroll-fades') === (el.scrollWidth > el.clientWidth))).toBe(true);
        return;
      }
      if (type === 'meeting_agenda' && sample === 'empty') {
        await expect(view.getByRole('heading', { name: 'No scheduled events', exact: true })).toBeVisible();
        return;
      }
      if (type === 'invitation_draft') {
        const heading = view.getByRole('heading', { name: example_data.title });
        await expect(heading).toBeVisible();
        await expect(view.getByText('Draft', { exact: true })).toBeVisible();
        const when = sample === 'titled' ? example_data.when : 'Thursday, October 15, 2026 · 10:00 AM–11:00 AM (UTC)';
        await expect(view.locator('dd')).toHaveText([when, example_data.recipients, example_data.agenda]);
        await expect.poll(() => heading.evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight)).toBe(true);
        if (sample !== 'titled') {
          await expect(view.getByRole('button', { name: 'Edit draft' })).toBeVisible();
          return;
        }
        const writes: unknown[] = [];
        await context.route('**/artifacts/art_snapshot/content', async route => {
          writes.push(route.request().postDataJSON());
          await route.fulfill({ status: 409, json: { detail: 'Draft changed' } });
        });
        await view.getByRole('button', { name: 'Edit draft' }).click();
        const save = view.getByRole('button', { name: 'Save' });
        await expect(save).toBeDisabled();
        await view.getByRole('button', { name: 'Remove Maya Chen' }).click();
        await expect(save).toBeDisabled();
        const to = view.getByRole('textbox', { name: 'To', exact: true });
        await to.fill('maya@example.com');
        await to.press('Enter');
        await expect(save).toBeDisabled();
        await view.getByRole('textbox', { name: 'Start date' }).fill('2026-10-15');
        await view.locator('input[name=start]').fill('10:00');
        await view.locator('input[name=end]').fill('09:30');
        await view.getByRole('combobox').fill('New York');
        await page.getByRole('option', { name: 'America/New York' }).first().click();
        await expect(save).toBeDisabled();
        await expect(view.getByText('End time must be after start time.')).toBeVisible();
        await view.getByRole('textbox', { name: 'End date' }).fill('2026-10-16');
        await view.getByRole('textbox', { name: 'End date' }).press('Tab');
        await save.click();
        await expect(view.getByText(/Couldn’t save the invitation/)).toBeVisible();
        await expect(view.getByRole('button', { name: 'Remove maya@example.com' })).toBeVisible();
        await view.getByRole('button', { name: 'Cancel' }).click();
        await expect(view.getByText('Maya Chen')).toBeVisible();
        expect(writes).toEqual([{ content: { title: example_data.title, agenda: example_data.agenda, date: '2026-10-15', endDate: '2026-10-16', start: '10:00', end: '09:30', timeZone: 'America/New_York', recipients: 'maya@example.com' }, expectedUpdatedAt: '2026-12-24T12:00:00Z' }]);
        return;
      }
      if (type === 'entity_brief') {
        await expect(view.getByText(example_data.summary)).toBeVisible();
        if (sample === 'empty') {
          await expect(view.getByRole('heading', { name: 'No evidence supplied.', exact: true })).toBeVisible();
        } else if (sample === 'single') {
          await expect(view.getByText('12 sessions')).toBeVisible();
          await expect(view.getByText('March report')).toBeVisible();
        } else {
          await expect(view.getByRole('heading', { name: 'Cedar Labs' })).toBeVisible();
          if (sample === 'small') {
            await expect(view.locator('tbody tr')).toHaveCount(8);
            await expect(view.getByRole('searchbox')).toHaveCount(0);
            await expect(view.getByRole('link', { name: /plans.example/ })).toHaveAttribute('href', 'https://plans.example/team');
            await expect(view.getByText('Internal notes', { exact: true })).toBeVisible();
            await expect(view.locator('tbody a')).toHaveCount(2);
            return;
          }
          await page.setViewportSize({ width: 360, height: 820 });
          await expect(view.getByRole('columnheader')).toHaveCount(1);
          await expect.poll(() => view.locator('acorn-table').evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
          await view.getByRole('searchbox', { name: 'Search evidence' }).fill('ledger');
          const match = view.locator('tbody tr');
          await expect(match).toHaveCount(1);
          await expect(match).toContainText('Overdue invoices');
          const link = match.getByRole('link', { name: /Billing ledger/ });
          await expect(link).toHaveAttribute('href', 'https://billing.example/ledger');
          await expect(link).toHaveAttribute('target', '_blank');
          await expect(match.getByText('0', { exact: true })).toBeVisible();
        }
        return;
      }
      if (type === 'data_dictionary') {
        await expect(view.getByRole('heading', { name: 'Sales model' })).toBeVisible();
        if (sample === 'small') {
          await expect(view.locator('tbody h4')).toHaveCount(8);
          await expect(view.getByRole('searchbox')).toHaveCount(0);
          return;
        }
        if (sample !== 'multiple') {
          await expect(view.getByRole('table')).toHaveCount(0);
          await expect(view.getByText(sample === 'single' ? 'Sum of order values' : 'No fields available.')).toBeVisible();
          return;
        }
        const search = view.getByRole('searchbox', { name: 'Search fields' });
        await view.getByRole('button', { name: /Type sorting/ }).click();
        await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
        await search.fill('territory');
        await page.setViewportSize({ width: 360, height: 820 });
        const cells = view.locator('tbody tr > :is(th, td)');
        await expect(cells).toHaveCount(1);
        for (const text of ['Region', 'Dimension', 'Assigned territory']) await expect(cells.getByText(text, { exact: true })).toBeVisible();
        await expect.poll(() => view.locator('acorn-table').evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
        await page.setViewportSize({ width: 1440, height: 900 });
        await expect(cells).toHaveCount(2);
        await expect(search).toHaveValue('territory');
        await expect(view.locator('tbody h4')).toHaveText(['Region']);
        await search.fill('unmatched');
        await expect(view.getByRole('heading', { name: 'No matching fields' })).toBeVisible();
        await view.getByRole('button', { name: 'Clear search' }).click();
        await expect(view.locator('tbody h4')).toHaveCount(9);
        await view.getByRole('button', { name: /Field/i }).first().click();
        await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
        await expect(view.locator('tbody h4').first()).toHaveText('Account');
        return;
      }
      if (type === 'action_list') {
        await expect(view.getByRole('heading', { name: 'Recommendations', exact: true })).toBeVisible();
        const items = view.getByRole('listitem');
        await expect(items).toHaveCount(example_data.rows.length);
        for (const [index, row] of example_data.rows.entries()) {
          const item = items.nth(index);
          await expect(item.getByRole('heading', { name: row.action })).toBeVisible();
          await expect(item.getByText(row.reason)).toBeVisible();
          await expect(item.getByText(String(index + 1) + '.', { exact: true })).toHaveCount(sample === 'multiple' ? 1 : 0);
        }
        if (sample === 'empty') await expect(view.getByRole('heading', { name: 'No recommendations yet.', exact: true })).toBeVisible();
        return;
      }
      if (type === 'work_item_draft') {
        await expect(view.getByRole('heading', { name: example_data.subject })).toBeVisible();
        await expect(view.getByText('Draft', { exact: true })).toBeVisible();
        await expect(view.getByText(example_data.details)).toHaveCSS('white-space', 'pre-wrap');
        const edit = view.getByRole('button', { name: 'Edit draft' });
        const name = view.getByRole('textbox', { name: 'Task name' });
        const save = view.getByRole('button', { name: 'Save' });
        await edit.click();
        await expect(name).toBeFocused();
        await name.fill(' ');
        await expect(save).toBeDisabled();
        await view.getByRole('button', { name: 'Cancel' }).click();
        await edit.click();
        await expect(name).toHaveValue(example_data.subject);
        await name.fill('Review checkout');
        await view.getByRole('combobox', { name: 'Priority' }).click();
        await page.getByRole('option', { name: 'High' }).click();
        await view.getByRole('textbox', { name: 'Due date' }).fill('2027-01-12');
        await view.getByRole('textbox', { name: 'Assignees' }).fill('Maya');
        const writes: unknown[] = [];
        await context.route('**/artifacts/art_snapshot/content', async route => {
          const body = route.request().postDataJSON();
          writes.push(body);
          if (writes.length === 1) return route.fulfill({ status: 409, json: { detail: 'Draft changed' } });
          const saved = { ...wire.artifacts.get(id)!, content: body.content, content_hash: "saved-task", updated_at: '2026-12-25T12:00:00Z' };
          wire.artifacts.set(id, saved);
          await route.fulfill({ json: saved });
        });
        await save.click();
        await expect(view.getByText(/Couldn’t save the task/)).toBeVisible();
        await expect(name).toHaveValue('Review checkout');
        await save.click();
        await expect(view.getByRole('heading', { name: 'Review checkout' })).toBeVisible();
        const write = { content: { ...example_data, subject: 'Review checkout', priority: 'high', dueDate: '2027-01-12', assignees: 'Maya' }, expectedUpdatedAt: '2026-12-24T12:00:00Z' };
        expect(writes).toEqual([write, write]);
        await page.reload();
        await expect(view.getByRole('heading', { name: 'Review checkout' })).toBeVisible();
        return;
      }
      if (type === 'work_board') {
        await page.setViewportSize({ width: 375, height: 844 });
        const lane = view.locator('[data-lane="active"]').locator('..');
        await expect(lane.getByText('Sam')).toBeVisible();
        await expect(lane.getByText('Friday')).toBeVisible();
        await expect(view.getByRole('heading', { name: 'Done' })).toBeInViewport();
        const writes: unknown[] = [];
        await context.route('**/artifacts/art_snapshot/content', async route => {
          const body = route.request().postDataJSON();
          writes.push(body);
          if (writes.length === 1) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } });
          const saved = { ...wire.artifacts.get(id)!, content: body.content };
          wire.artifacts.set(id, saved);
          await route.fulfill({ json: saved });
        });
        const move = lane.getByRole('button', { name: 'Move Review prototype' });
        await move.focus();
        await move.press('Enter');
        const menu = page.getByRole('menu', { name: 'Move Review prototype' });
        await expect(menu).toBeFocused();
        await page.keyboard.press('End');
        await page.keyboard.press('Enter');
        await expect(lane.getByRole('alert')).toBeVisible();
        await move.press('Enter');
        await expect(menu).toBeFocused();
        await page.keyboard.press('End');
        await page.keyboard.press('Enter');
        const done = view.locator('[data-lane="done"]').locator('..');
        await expect(done.getByText('Review prototype')).toBeVisible();
        await page.setViewportSize({ width: 1360, height: 900 });
        const todo = view.locator('[data-lane="todo"]').locator('..');
        await done.getByText('Review prototype').dragTo(todo);
        await expect(todo.getByText('Review prototype')).toBeVisible();
        expect(writes).toHaveLength(3);
        expect(writes[2]).toMatchObject({ content: { tasks: [{ ...example_data.tasks[0], column: 'todo' }] } });
        expect(writes[1]).toMatchObject({ content: { tasks: [{ ...example_data.tasks[0], column: 'done' }] } });
      }
      await expect(view.getByText(sample, { exact: false }).first()).toBeVisible({ timeout: 5000 });
      await expect(view.getByRole('alert')).toHaveCount(0);
      if (type === 'message_history') {
        const message = view.getByRole('region', { name: 'Messages' }).getByRole('article');
        await expect(message.getByRole('heading', { name: 'Sam' })).toBeVisible();
        await expect(message.locator('time')).toHaveText('10:00');
        await expect(message.getByText(sample)).toBeVisible();
      } else {
        await expect(view.locator('[data-acorn-renderer-node]').first()).toBeVisible();
      }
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

for (const resource of ['agent', 'guardrail', 'knowledge_base'] as const) {
test(`editing the ${resource} draft preserves settings and Create uses the saved revision`, async ({ context, page }) => {
  grantAccessToken(context, { scope: 'agentflow:admin' });
  const wire = sdkChatApi();
  const id = 'art_review';
  const type = 'draft_' + resource;
  const definition = resource === 'agent'
    ? { name: 'RepoGuide', description: 'Read files.', available: false, max_turns: 12, tool_ids: ['read_files'] }
    : resource === 'knowledge_base'
    ? { name: 'Repo Guide', description: 'Read files.', icon: 'book', tags: ['Python'],
        source: { type: 'website', url: 'https://flask.palletsprojects.com/en/stable/', max_crawl_depth: 0, max_crawl_pages: 1 } }
    : { name: 'Repo Guide', description: 'Read files.', stage: 'response', policy: 'Block private files.',
        model: 'gpt-5.4-mini', execution_mode: 'blocking', on_violation: 'replace', replacement_message: 'Private file.',
        cadence: 'every_turn', check_every_n_messages: 1 };
  const draft = {
    id, conversation_id: savedChatId, artifact_type: type, preview: { title: 'Repo Guide' },
    content: { definition },
    content_hash: 'a'.repeat(64), updated_at: '2026-12-24T12:00:00Z', state: { stream_status: 'complete' },
  };
  wire.artifactTypes.set(type, 'panel');
  wire.artifactViews.set(type, { default_status: 'Draft', state_actions: { created: 'created_at', discarded: 'discarded_at' } });
  wire.artifacts.set(id, draft);
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Draft an agent.' },
    { id: 'response', role: 'assistant', content: `<artifact-marker id="${id}" type="${type}" title="Repo Guide" stream_status="complete" />` },
  ]);
  const { close } = await connectLiveChat(context, page, wire, '/chat/conversations?tenant=sdk-tools-a');
  let releaseSave!: () => void;
  const saving = new Promise<void>(resolve => { releaseSave = resolve; });
  let releaseCreate!: () => void;
  const creating = new Promise<void>(resolve => { releaseCreate = resolve; });
  try {
    const writes: unknown[] = [];
    await context.route('**/artifacts/art_review/content', async route => {
      await saving;
      const body = route.request().postDataJSON();
      writes.push(body);
      Object.assign(draft, { content: body.content, content_hash: 'b'.repeat(64) });
      await route.fulfill({ json: draft });
    });
    await context.route(`**/${resource.replace('_', '-')}s/from-draft`, async route => {
      await creating;
      writes.push(route.request().postDataJSON());
      Object.assign(draft.state, { created: true, [resource + '_id']: 'saved' });
      await route.fulfill({ status: 201, json: { resource_type: resource, resource_id: 'saved' } });
    });
    await waitForChatComposer(page);
    const slat = page.locator('acorn-artifact-result-item');
    await expect(slat.getByText('Draft', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Open Repo Guide' }).click();
    const panel = page.locator('acorn-panel[data-acorn-chat-artifact]:visible');
    const button = (name: string) => panel.getByRole('button', { name, exact: true });
    await page.setViewportSize({ width: 360, height: 740 });
    const header = panel.locator('[slot="header"]');
    await expect(header.locator('acorn-badge')).toHaveText('Draft');
    await expect.poll(() => header.locator('h3').evaluate(title => title.scrollWidth <= title.clientWidth)).toBe(true);
    await button('Discard draft').click();
    await page.locator('[data-acorn-confirmation-dialog-cancel]:visible').click();
    if (resource === 'guardrail') {
      await expect(panel.getByText('Private file.', { exact: true })).toBeVisible();
      await expect(panel.getByText('Block private files.', { exact: true })).toBeVisible();
    }
    await button('Edit draft').click();
    await expect(panel.getByRole('switch')).toHaveCount(0);
    await expect(panel.getByLabel('Max turns')).toHaveCount(0);
    if (resource === 'knowledge_base') {
      await panel.getByLabel('Website URL').fill('javascript:alert(1)');
      await button('Save').click();
      await expect(panel.getByText('Enter an HTTP or HTTPS address without credentials.')).toBeVisible();
      expect(writes).toHaveLength(0);
      await panel.getByLabel('Website URL').fill('https://flask.palletsprojects.com/en/stable/');
      await panel.getByLabel('Page limit').fill('25');
    }
    await panel.getByLabel('Description').fill('Explain files.');
    if (resource === 'agent') {
      await context.route('**/artifacts/art_review/content', route => route.fulfill({ status: 422, json: { detail: 'Rejected' } }), { times: 1 });
      await button('Save').click();
      await expect(panel.getByText(/Couldn’t save your edits/)).toBeVisible();
      await expect(panel.getByLabel('Description')).toHaveValue('Explain files.');
      await expect(button('Save')).toBeEnabled();
    }
    await button('Save').click();
    await expect(button('Save')).toHaveAttribute('aria-busy', 'true');
    await expect(panel.getByLabel('Description')).toHaveValue('Explain files.');
    releaseSave();
    await expect(panel.getByText('Explain files.', { exact: true })).toBeVisible();
    await button('Create').click();
    await expect(button('Create')).toHaveAttribute('aria-busy', 'true');
    await expect(panel.locator('button[aria-busy=true]:visible')).toHaveCount(1);
    await expect(button('Create')).toBeDisabled();
    releaseCreate();
    await expect(panel.getByText('Created', { exact: true })).toBeVisible();
    await expect(button('Discard draft')).toHaveCount(0);
    await panel.getByRole('button', { name: 'Close artifact' }).click();
    await expect(slat.getByText('Created', { exact: true })).toBeVisible();
    expect(writes).toEqual([
      { content: { definition: { ...definition, ...(resource === 'agent' ? { label: null } : {}),
          ...(resource === 'knowledge_base' ? { source: { ...definition.source, max_crawl_pages: 25 } } : {}), description: 'Explain files.' } }, expectedUpdatedAt: draft.updated_at },
      { draft_id: id, expected_content_hash: 'b'.repeat(64) },
    ]);
  } finally {
    releaseSave();
    releaseCreate();
    await close();
  }
});
}

test('saved email keeps recipients, subject, message and attachments readable on a phone', async ({ context, page }) => {
  const wire = sdkChatApi();
  const id = 'art_email';
  const address = 'long-recipient-address-for-renewal-review@example.com';
  wire.artifactTypes.set('draft_email', 'panel');
  const revision = '2026-12-24T12:00:00Z';
  const email = {
    id, updated_at: revision, conversation_id: savedChatId, artifact_type: 'draft_email', preview: { title: 'Renewal' },
    content: {
      to: [address, 'ava@example.com'], cc: null, bcc: 'maya@example.com',
      reply_to_email_id: '6e92b5ea-1633-4555-b742-cab5b3e38a05', reply_all: true,
      subject: 'Renewal', body: 'Hello,\n\nPlease review the attached proposal.',
      attachments: [{ name: 'Proposal.pdf', content_type: 'application/pdf' }],
    },
    state: { stream_status: 'complete' },
  };
  wire.artifacts.set(id, email);
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Draft a renewal email.' },
    { id: 'response', role: 'assistant', content: `<artifact-marker id="${id}" type="draft_email" title="Renewal" stream_status="complete" />` },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    await page.setViewportSize({ width: 320, height: 720 });
    await page.getByRole('button', { name: 'Open Renewal', exact: true }).click();
    const panel = page.locator('acorn-panel[data-acorn-chat-artifact]').filter({ visible: true });
    const action = (name: string) => panel.getByRole('button', { name, exact: true });
    await expect(action('Edit To')).toHaveText(address + ', ava@example.com');
    await expect(action('Edit Bcc')).toHaveText('maya@example.com');
    await expect(panel.getByText('Reply all')).toBeVisible();
    await expect(panel.getByRole('button', {name:/send|gmail|upload|create|discard|edit draft|^save$/i})).toHaveCount(0);
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    const proposal = action('Remove Proposal.pdf');
    const row = panel.getByText('Proposal.pdf');
    const removeHost = proposal.locator('..');
    await page.mouse.move(0, 0);
    await expect(removeHost).toHaveCSS('clip-path', 'inset(50%)');
    await row.hover();
    await expect(removeHost).toHaveCSS('clip-path', 'none');
    await page.mouse.move(0, 0);
    await proposal.focus();
    await expect(removeHost).toHaveCSS('clip-path', 'none');
    const writes: unknown[] = [];
    await context.route('**/artifacts/art_email/content', async route => {
      writes.push(route.request().postDataJSON());
      await route.fulfill({ status: 409, json: { detail: 'Draft changed' } });
    });
    await action('Edit To').click();
    const to = panel.getByRole('textbox', {name:'To', exact:true});
    await to.evaluate(input => {
      const clipboardData = new DataTransfer();
      clipboardData.setData('text/plain', 'pat@example.com;invalid');
      input.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData }));
    });
    await expect(action('Remove pat@example.com')).toBeVisible();
    let uploads = 0;
    await context.route('**/attachments/policy', route => route.fulfill({ json: { max_file_size_bytes: 1024, max_file_count: 10 } }));
    await context.route('**/attachments', async route => {
      if (route.request().method() !== 'POST') return route.fallback();
      uploads++;
      await route.fulfill({ json: { file_id: 'file_xyz', original_name: 'Notes.txt', file_size: 11 } });
    });
    const addNotes = () => panel.locator('input[type=file]').setInputFiles({
      name: 'Notes.txt', mimeType: 'text/plain', buffer: Buffer.from('Draft notes'),
    });
    await panel.locator('input[type=file]').setInputFiles({ name:'Oversized.txt', mimeType:'text/plain', buffer:Buffer.alloc(1025) });
    await expect(panel.getByText(/Each attachment must/)).toBeVisible();
    await addNotes();
    await action('Preview Notes.txt').press('Enter');
    await expect(page.getByText('Draft notes', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Close preview' }).click();
    const message = panel.getByRole('textbox', { name:'Message' });
    await message.click();
    await expect(message).toBeFocused();
    await page.keyboard.press('ControlOrMeta+a');
    await expect.poll(() => message.evaluate(node => node.ownerDocument.getSelection()?.toString())).toContain('Please review the attached proposal.');
    await message.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await page.keyboard.press('ControlOrMeta+b');
    await expect(message.locator('strong').last()).toHaveText('Please review the attached proposal.');
    await page.keyboard.type('Review this');
    await expect(message.locator('strong')).toHaveText('Review this');
    await action('Edit subject').click();
    const subject = panel.getByRole('textbox', {name:'Subject'});
    await subject.fill('Unsaved');
    await action('Close artifact').click();
    await page.getByRole('button', { name: 'Open Renewal', exact: true }).click();
    await expect(action('Edit subject')).toHaveText('Unsaved');
    await expect(message.locator('strong')).toHaveText('Review this');
    await expect(action('Preview Notes.txt')).toBeVisible();
    expect(uploads).toBe(0);
    await action('Remove invalid').click();
    await expect(panel.getByText(/Couldn’t save the draft/)).toBeVisible();
    await expect(action('Edit subject')).toHaveText('Unsaved');
    const attachment = panel.locator('.acorn-chat-attachment-row').filter({ hasText: 'Notes.txt' });
    const removeNotes = action('Remove Notes.txt');
    const previewNotes = action('Preview Notes.txt');
    for (const target of [previewNotes, removeNotes]) {
      await target.hover();
      await expect(removeNotes.locator('..')).toHaveCSS('clip-path', 'none');
      await expect(attachment).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
      await expect(target).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
      await expect(target).toHaveCSS('cursor', 'pointer');
    }
    await expect(removeHost).toHaveCSS('clip-path', 'inset(50%)');
    await row.hover();
    await proposal.click();
    await expect(panel.getByText(/Couldn’t save the draft/)).toBeVisible();
    expect(uploads).toBe(1);
    const notes = { file_id: 'file_xyz', name: 'Notes.txt', size: 11, type: 'text/plain' };
    const content = { ...email.content, subject: 'Unsaved', body: expect.stringMatching(/<strong>Review(?:\s|&nbsp;)this<\/strong>/),
      to: address + ', ava@example.com, pat@example.com' };
    expect(writes).toEqual([
      { content: { ...content, attachments: [...email.content.attachments, notes] }, expectedUpdatedAt: revision },
      { content: { ...content, attachments: [notes] }, expectedUpdatedAt: revision },
    ]);
  } finally { await close(); }
});
