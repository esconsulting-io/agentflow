import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const views = {
  event_schedule: 'Design review', meeting_agenda: 'Design review', invitation_draft: 'Review the prototype.',
  message_draft: 'Please review the updated mockups.', message_history: 'The prototype is ready.',
  work_item_draft: 'Review prototype', work_board: 'Review prototype', record_review: 'Central',
  change_results: 'Missing owner', entity_brief: '12 sessions', action_list: 'Schedule a review',
  data_dictionary: 'Sum of order values', automation_outline: 'Summarize weekly changes',
  vote_summary: 'Fewer assumptions', record_list: 'Prototype', news_digest: 'New studio opens',
};

for (const [type, sample] of Object.entries(views)) {
  test('saved chat renders the packaged ' + type + ' view in Acorn', async ({ context, page }) => {
    const wire = sdkChatApi();
    const path = '../agentflow_core/bundled/artifacts/' + type;
    const mdx_source = await readFile(path + '/VIEW.a2mdx', 'utf8');
    const example_data = JSON.parse(await readFile(path + '/EXAMPLE.json', 'utf8'));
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
      await expect(view.getByText(sample, { exact: false }).first()).toBeVisible({ timeout: 5000 });
      await expect(view.getByRole('alert')).toHaveCount(0);
      await expect(view.locator('[data-acorn-renderer-node]').first()).toBeVisible();
    } finally {
      await close();
    }
  });
}
