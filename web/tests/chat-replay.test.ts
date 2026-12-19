import test from 'node:test';
import assert from 'node:assert/strict';
import { createChatReplay } from '../src/lib/chat-replay.ts';
const draft = (text: string) => ({ parts: [{ type: 'text' as const, text }], attachments: [] });
function fixture() {
  const work: { run: () => void; cancelled: boolean }[] = [];
  const replay = createChatReplay(() => {}, run => {
    const item = { run, cancelled: false }; work.push(item); return () => { item.cancelled = true; };
  });
  return { replay, work };
}
test('late replay updates stay with their conversation and cannot cross a stopped/retried attempt', () => {
  const { replay, work } = fixture(); replay.send('delivery', draft('Review this'));
  const origin = replay.get('delivery')!, original = work.map(item => item.run), turn = origin.turns[0]!;
  original[0]!(); assert.equal(turn.tool, true); replay.stop('delivery');
  original.at(-1)!(); assert.equal(turn.status, 'cancelled');
  replay.draft('delivery', draft('A newer draft')); replay.retry('delivery', turn.id);
  original.at(-1)!(); assert.equal(turn.status, 'pending'); assert.equal(turn.text, '');
  replay.send('research', draft('A different conversation'));
  for (const item of work.slice(4, 8)) item.run();
  assert.equal(turn.status, 'completed'); assert.equal(replay.get('research')!.turns.at(-1)!.status, 'pending');
  assert.deepEqual(origin.draft, draft('A newer draft')); replay.dispose();
});
test('sending respects availability and retains copied draft and attachment data', () => {
  const { replay } = fixture(); assert.equal(replay.send('delivery', draft('   ')), false);
  const file = replay.addFile('delivery', { name: 'fictional-notes.txt', size: 12 })!;
  const input = { parts: [{ type: 'text' as const, text: 'Review' }], attachments: [{ id: file.id, ready: true }] };
  replay.draft('delivery', input); input.parts[0]!.text = 'Mutation';
  assert.equal(replay.get('delivery')!.draft.parts[0]!.type, 'text');
  assert.deepEqual(replay.get('delivery')!.draft.parts, [{ type: 'text', text: 'Review' }]);
  assert.equal(replay.send('delivery', replay.get('delivery')!.draft), true);
  assert.equal(replay.send('delivery', draft('Duplicate while running')), false);
  assert.deepEqual(replay.get('delivery')!.turns[0]!.files, [file]); replay.dispose();
});
test('a stale terminal callback cannot detach cancellation of a newer attempt', () => {
  const { replay, work } = fixture(); replay.send('delivery', draft('Review'));
  const oldFinal = work[3]!.run, turn = replay.get('delivery')!.turns[0]!;
  replay.stop('delivery'); replay.retry('delivery', turn.id); oldFinal();
  replay.stop('delivery'); assert.equal(work.slice(4).every(item => item.cancelled), true); replay.dispose();
});
test('failed replay retains actual artifact availability and retries without changing a newer draft', () => {
  const { replay, work } = fixture(); replay.send('delivery', draft('Fail this replay'), true);
  for (const item of work) item.run(); const conversation = replay.get('delivery')!, turn = conversation.turns[0]!;
  assert.equal(turn.status, 'failed'); replay.selectArtifact('delivery', turn.id); assert.equal(conversation.selectedArtifact, turn.id);
  replay.draft('delivery', draft('Keep this')); replay.retry('delivery', turn.id);
  assert.equal(conversation.selectedArtifact, null); assert.equal(turn.attempt, 2); assert.deepEqual(conversation.draft, draft('Keep this')); replay.dispose();
});
test('disposed replay rejects late work and selection never invents an artifact', () => {
  const { replay, work } = fixture(); replay.send('delivery', draft('Review'));
  replay.selectArtifact('delivery', 'not-a-turn'); assert.equal(replay.get('delivery')!.selectedArtifact, null);
  replay.dispose(); for (const item of work) item.run();
  assert.equal(replay.get('delivery')!.turns[0]!.status, 'pending'); assert.equal(replay.send('delivery', draft('After teardown')), false);
});
