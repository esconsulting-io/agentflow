import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createChatSkillsAuthoring } from '../src/lib/chat-skills-authoring.ts';
import { createDemoSkillsAuthoringHost } from '../src/lib/demo-skills-authoring.ts';
import { defaultDemoContext } from '../src/lib/demo-scope-directory.ts';
import { skillsContextKey } from '../src/lib/skills.ts';
import { SKILLS_AUTHORING_PREFILL, SKILLS_AUTHORING_PROMPT, type SkillsAuthoringIntent } from '../src/lib/skills-authoring.ts';

const occurrence = { artifactId: 'draft', version: 4, type: 'draft_skill' as const, occurrenceId: 'result', attemptId: 'attempt' };
const intent: SkillsAuthoringIntent = { id: 'launch', contextKey: skillsContextKey(defaultDemoContext), context: defaultDemoContext, origin: '/configuration/skills?query=retained#origin', prompt: SKILLS_AUTHORING_PROMPT, prefill: SKILLS_AUTHORING_PREFILL, autoSend: true as const };
const settled = async () => { for (let i = 0; i < 40; i++) await Promise.resolve(); };

test('Skills Chat waits for a fresh conversation, sends the exact seed once and keeps subsequent messages in that conversation', async t => {
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; }), calls: { view: string; body: unknown }[] = [];
  t.mock.method(globalThis, 'fetch', async (url: Parameters<typeof fetch>[0], options?: RequestInit) => {
    const view = new URL(String(url), 'https://demo.invalid').searchParams.get('view')!;
    calls.push({ view, body: options?.body ? JSON.parse(String(options.body)) : null });
    if (view === 'reset') { await held; return Response.json({ conversationId: 'fresh' }); }
    return Response.json({ conversationId: 'fresh', text: 'Generated', occurrences: [occurrence] });
  });
  const controller = createChatSkillsAuthoring({ currentContextKey: () => intent.contextKey, navigateToChat() {} });
  await controller.bridge.launch(intent, createDemoSkillsAuthoringHost(defaultDemoContext));
  const start = controller.start(); await controller.start();
  assert.equal(controller.state.phase, 'starting'); assert.deepEqual(calls.map(call => call.view), ['reset']);
  release(); await start; await settled();
  assert.deepEqual(calls, [{ view: 'reset', body: {} }, { view: 'send', body: { conversationId: 'fresh', text: SKILLS_AUTHORING_PROMPT } }]);
  assert.equal(controller.state.turns[0]!.response, 'Generated');
  assert.equal(controller.send('A follow-up'), true); await settled();
  assert.deepEqual(calls.at(-1)!.body, { conversationId: 'fresh', text: 'A follow-up' });
  await controller.bridge.launch(intent, createDemoSkillsAuthoringHost(defaultDemoContext)); await controller.start();
  assert.equal(calls.filter(call => call.view === 'reset').length, 1); controller.dispose();
});

test('a rejected or retired Skills reset cannot send into an earlier conversation', async t => {
  const calls: string[] = []; let rejectReset = true, release!: () => void;
  t.mock.method(globalThis, 'fetch', async (url: Parameters<typeof fetch>[0]) => {
    calls.push(new URL(String(url), 'https://demo.invalid').searchParams.get('view')!);
    if (rejectReset) return new Response('Rejected', { status: 503 });
    await new Promise<void>(resolve => { release = resolve; }); return Response.json({ conversationId: 'late' });
  });
  const controller = createChatSkillsAuthoring({ currentContextKey: () => intent.contextKey, navigateToChat() {} });
  const host = createDemoSkillsAuthoringHost(defaultDemoContext);
  await controller.bridge.launch(intent, host); await controller.start(); await controller.start();
  assert.equal(controller.state.phase, 'failed'); assert.match(controller.state.message, /Reload/);
  assert.equal(controller.send('Must not send'), false); assert.deepEqual(calls, ['reset']);
  rejectReset = false; await controller.bridge.launch({ ...intent, id: 'second' }, host);
  const pending = controller.start(); controller.retireContext(); release(); await pending;
  assert.equal(controller.state.intent, null); assert.equal(controller.state.conversationId, null);
  assert.deepEqual(calls, ['reset', 'reset']); controller.dispose();
});

test('Skills selection and navigation retain dirty edits on Keep, discard only after confirmation, and block uncertain writes', async () => {
  const controller = createChatSkillsAuthoring({ currentContextKey: () => intent.contextKey, navigateToChat() {} });
  await controller.bridge.launch(intent, createDemoSkillsAuthoringHost(defaultDemoContext)); await controller.open(occurrence);
  let dirty = true, blocked = false, discarded = 0, left = false;
  controller.bindEditor({ get requiresLeaveGuard() { return dirty; }, get contextBlocked() { return blocked; }, discardLocal() { discarded++; dirty = false; } });
  const keep = controller.close(); assert.equal(controller.state.leaveOpen, true); controller.keepEditing();
  assert.equal(await keep, false); assert.equal(controller.state.selected?.artifactId, 'draft'); assert.equal(discarded, 0);
  blocked = true; assert.equal(await controller.requestWorkspaceLeave(() => { left = true; }), false);
  assert.equal(left, false); assert.equal(controller.state.leaveOpen, false);
  blocked = false; const leave = controller.requestWorkspaceLeave(() => { left = true; }); controller.discardChanges();
  assert.equal(await leave, true); assert.equal(left, true); assert.equal(discarded, 1); controller.dispose();
});

test('discarding an unsent Chat message does not reset a clean confirmed Skills editor', async () => {
  const controller = createChatSkillsAuthoring({ currentContextKey: () => intent.contextKey, navigateToChat() {} });
  await controller.bridge.launch(intent, createDemoSkillsAuthoringHost(defaultDemoContext)); await controller.open(occurrence);
  let reset = false, returned = false;
  controller.bindEditor({ requiresLeaveGuard: false, contextBlocked: false, discardLocal() { reset = true; } });
  controller.setDraft('An unsent message');
  const leaving = controller.requestWorkspaceLeave(() => { assert.equal(reset, false); returned = true; });
  assert.equal(controller.state.leaveOpen, true); controller.discardChanges();
  assert.equal(await leaving, true); assert.equal(returned, true); assert.equal(reset, false); controller.dispose();
});

test('an asynchronous Skills return keeps the original launch until verification and navigation succeed', async () => {
  const controller = createChatSkillsAuthoring({ currentContextKey: () => intent.contextKey, navigateToChat() {} });
  await controller.bridge.launch(intent, createDemoSkillsAuthoringHost(defaultDemoContext));
  let release!: () => void, navigated = false;
  const verified = new Promise<void>(resolve => { release = resolve; });
  const leaving = controller.requestWorkspaceLeave(async () => { await verified; navigated = true; });
  try {
    await settled(); assert.equal(controller.state.intent, intent); assert.equal(navigated, false);
    release(); assert.equal(await leaving, true); assert.equal(navigated, true); assert.equal(controller.state.intent, null);
  } finally { release(); await leaving; controller.dispose(); }
});
