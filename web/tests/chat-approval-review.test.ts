import assert from 'node:assert/strict';
import test from 'node:test';
import { prepareApprovalReview, redactToolInput } from '../src/lib/chat-approval-review.ts';

test('email approval shows resolved recipients and message details with redacted inspection content', () => {
  const args = {
    to: 'original@example.com',
    reply_all: true,
    subject: 'Meeting notes',
    body: 'Read the notes at https://reader:fixture-password@example.com/notes.',
    headers: { Authorization: 'Bearer fixture-bearer' },
    nested: '{"api_key":"fixture-key","max_tokens":256}',
  };
  const { title, review } = prepareApprovalReview('send_email', args, {
    to: [{ email: 'teammate@example.com' }],
    cc: [],
    bcc: [{ email: 'partner@example.net', external: true }],
    attachments: [],
    reply_to: { subject: 'Meeting notes', from: 'assistant@example.com' },
  }, false);
  assert.equal(title, 'Reply to email');
  assert.deepEqual(review.summary.find(row => row.id === 'bcc'), {
    id: 'bcc', label: 'Bcc', kind: 'list', items: [{ id: '0', text: 'partner@example.net', badge: 'External' }],
  });
  assert.match(JSON.stringify(review.summary), /teammate@example.com/);
  assert.match(JSON.stringify(review.summary), /Meeting notes from assistant@example.com/);
  assert.doesNotMatch(JSON.stringify(review), /fixture-(password|bearer|key)/);
  assert.equal(JSON.parse(review.parameters!).headers.Authorization, '[REDACTED]');
  assert.deepEqual(JSON.parse(JSON.parse(review.parameters!).nested), { api_key: '[REDACTED]', max_tokens: 256 });
  assert.deepEqual(JSON.parse(redactToolInput(JSON.stringify(args))), JSON.parse(review.parameters!));
  assert.equal(args.headers.Authorization, 'Bearer fixture-bearer');
});

test('record approval summarizes the requested target and proposed fields', () => {
  const { title, review } = prepareApprovalReview('update_record', {
    record: { name: 'Northstar' }, fields: { current_stage: 'Renewal', budget: 0, notify: false },
  }, undefined, false);
  assert.equal(title, 'Update record');
  assert.deepEqual(review.summary.map(row => row.kind === 'text' && [row.label, row.value]), [
    ['Record', 'Northstar'], ['Current stage', 'Renewal'], ['Budget', '0'], ['Notify', 'No'],
  ]);
});
