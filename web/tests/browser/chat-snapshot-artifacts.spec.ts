import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const views = {
  event_schedule: 'Design review', meeting_agenda: 'Design review', invitation_draft: 'Review the prototype.',
  message_draft: 'Please review the updated mockups.', message_history: 'The prototype is ready.',
  work_item_draft: 'Review prototype', work_board: 'Review prototype', record_review: 'Central',
  change_results: 'Missing owner', entity_brief: '12 sessions',
  data_dictionary: 'Sum of order values', automation_outline: 'Summarize weekly changes',
  vote_summary: 'Fewer assumptions', record_list: 'Prototype', news_digest: 'New studio opens',
};

const cases = [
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
