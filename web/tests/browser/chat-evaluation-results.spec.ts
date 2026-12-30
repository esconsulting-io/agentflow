import { createUiReviewCapture, createUiReviewProbes } from '../../vendor/bugspray-ui-review/probes/bugspray-probes.mjs';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const id = 'eval_123456789012345678901234';
const available = (value: number, unit: string) => ({ value, unit, status: 'available' });
const now = '2026-11-19T15:30:00Z';
const candidates = [
  { label: 'baseline', model_id: 'openai/gpt-5.4-mini', cost: 0.008, seconds: 2.4, passed: 16 },
  { label: 'revised_prompt', model_id: 'openai/gpt-5.4', cost: 0.03, seconds: 4.8, passed: 18 },
];

for (const mode of ['standard', 'agreement', 'retry', 'empty', 'saved baseline', 'multiple']) {
  test('chat evaluation results · ' + mode, async ({ context, page }) => {
    const wire = sdkChatApi();
    wire.artifactTypes.set('evaluation_results', 'inline');
    wire.artifacts.set('art_results', {
      id: 'art_results', conversation_id: savedChatId, artifact_type: 'evaluation_results',
      content: { run_id: id }, state: { stream_status: 'complete' },
    });
    wire.messages.set(savedChatId, [
      { id: 'request', role: 'user', content: 'Compare the support agents.' },
      { id: 'reply', role: 'assistant', content: '<artifact-marker id="art_results" type="evaluation_results" stream_status="complete" />' },
    ]);
    const fetch = wire.fetcher;
    const agreement = mode === 'agreement';
    let retry = mode === 'retry';
    const configs = mode === 'empty' ? [] : [...candidates];
    if (mode === 'multiple') configs.push({ ...candidates[1]!, label: 'other' });
    if (mode === 'saved baseline') configs[1] = { ...candidates[1]!, cost: 0 };
    const summary = {
      ...(mode === 'saved baseline' ? { source_evaluation: { baseline_candidate_position: 1, session_id: 's1', run_id: 'original' } } : {}),
      id, name: 'Support response quality', owner_user_id: 'reviewer', status: 'completed', created_at: now, updated_at: now,
      question_set_ids: ['support'], max_cost_usd: null, judge: { model_id: 'judge', reasoning: { mode: 'default' } },
      first_question: 'Where is the handbook?', question_count: 1, candidate_attempt_count: configs.length, completed_candidate_attempt_count: configs.length,
      total_cost: available(0.76, 'usd_total'), total_execution_time: available(144, 'seconds'),
    };
    wire.fetcher = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : input);
      if (url.pathname.endsWith('/evals/runs/' + id)) {
        if (retry) {
          retry = false;
          return Promise.resolve(Response.json({ detail: 'Unavailable' }, { status: 503 }));
        }
        return Promise.resolve(Response.json({ ...summary, questions: [{
          id: 'q1', position: 0, turns: [{ question: summary.first_question, expected_answer: 'In the help center.', ...(agreement ? { reviewed_turn_count: 1 } : {}) }],
          candidate_attempts: configs.map(({ label, model_id }, candidate_position) => ({
            id: 'answer-' + candidate_position, label, model_id, candidate_position, question_id: 'q1', agent_id: 'support',
            reasoning: { mode: 'default' }, attempt_number: 1, conversation_id: null, candidate_answer: 'In the help center.', status: 'completed', judge_attempts: [],
          })),
        }] }));
      }
      if (url.pathname.endsWith('/evals/runs/' + id + '/report')) {
        return Promise.resolve(Response.json({ ...summary, run_id: id, questions: [{ question_id: 'q1' }],
          candidates: configs.map(({ model_id, cost, seconds, passed }, candidate_position) => ({
            candidate_position, model_id, planned_attempts: 20, scored_attempts: 20, planned_task_success: available(passed / 20, 'ratio'),
            conditional_accuracy: available(passed / 20, 'ratio'), scoring_coverage: available(1, 'ratio'),
            cost: available(cost, 'usd'), latency: available(seconds, 'seconds'), tokens: available(110, 'count'),
            ...(agreement ? { matched: { scored: 20, passed, excluded: 1, false_passes: 1, false_failures: 19 - passed } } : {}),
          })),
        }));
      }
      return fetch(input, init);
    };
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await waitForChatComposer(page);
      const view = page.locator('[data-acorn-chat-inline-media]');
      if (mode === 'retry') {
        await expect(view.getByRole('alert')).toBeVisible();
        const retryButton = view.getByRole('button', { name: 'Retry' });
        const message = await view.getByText('Couldn’t load results.', { exact: true }).boundingBox();
        const button = await retryButton.boundingBox();
        expect(Math.abs(message!.y + message!.height / 2 - button!.y - button!.height / 2)).toBeLessThanOrEqual(1);
        await retryButton.click();
      }
      await expect(view.getByRole('heading', { name: summary.name })).toBeVisible();
      await expect(view.getByRole('link', { name: 'Open evaluation' })).toHaveAttribute('href', new RegExp(id));
      if (mode === 'empty') {
        await expect(view.getByRole('heading', { name: 'No results yet.', exact: true })).toBeVisible();
        return;
      }
      const table = view.getByRole('table');
      if (mode === 'multiple') {
        await expect(table.getByRole('rowheader')).toHaveCount(3);
        await expect(table.getByRole('columnheader', { name: 'Model' })).toBeVisible();
        return;
      }
      if (mode === 'saved baseline') {
        await expect(table.getByRole('row', { name: /Judged accuracy/ }).getByRole('cell')).toHaveText(['90%', '80%', '−10 pp']);
        await expect(table.getByRole('row', { name: /Cost/ }).getByRole('cell')).toHaveText(['$0.00', '$0.008', '—']);
        return;
      }
      await expect(table.getByRole('columnheader')).toHaveText(['Metric', 'Baseline', 'Candidate', 'Change']);
      const score = table.getByRole('row', { name: agreement ? /Agreement/ : /Judged accuracy/ });
      await expect(score.getByRole('cell')).toHaveText(agreement ? ['80% (16/20)', '90% (18/20)', '+10 pp'] : ['80%', '90%', '+10 pp']);
      await expect(table.getByRole('row', { name: /Cost/ }).getByRole('cell')).toHaveText(['$0.008', '$0.03', '+275%']);
      await expect(table.getByRole('row', { name: /Latency/ }).getByRole('cell')).toHaveText(['2.4 s', '4.8 s', '+100%']);
      if (agreement) await expect(table.getByRole('row', { name: /False failures/ }).getByRole('cell')).toHaveText(['3', '1', '−2']);
      await page.setViewportSize({ width: 375, height: 900 });
      await expect(table).toBeHidden();
      await expect(view.getByText('+10 pp', { exact: true }).filter({ visible: true })).toBeVisible();
      const probes = createUiReviewProbes(createUiReviewCapture(page, page.url(), 'Evaluation comparison'), 250);
      await probes.run('no-horizontal-overflow', { workspace: page.locator('html'), width: 375 });
      await expect(view.getByRole('heading', { name: 'Baseline', exact: true })).toBeVisible();
      const cost = view.getByText('$0.008', { exact: true }).filter({ visible: true });
      await expect(cost).toBeVisible();
      await expect.poll(() => cost.evaluate(el => {
        const label = el.closest('dd')!.previousElementSibling!.getBoundingClientRect();
        const value = el.getBoundingClientRect();
        return Math.abs((label.top + label.bottom - value.top - value.bottom) / 2);
      })).toBeLessThanOrEqual(1);
      if (agreement) {
        await expect(view.getByText('80% (16/20)', { exact: true }).filter({ visible: true })).toBeVisible();
        await expect(view.getByText(/attempts? excluded/i)).toHaveCount(0);
      }
    } finally { await close(); }
  });
}
