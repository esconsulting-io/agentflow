import assert from 'node:assert/strict';
import test from 'node:test';
import { createDemoChatRepository } from '../src/lib/demo-chat-repository.ts';
import { createDemoWorkspaceFilesRepository } from '../src/lib/demo-workspace-files-repository.ts';
import { createDemoWikiRepository } from '../src/lib/demo-wiki-repository.ts';
import { createDemoMemoryCapabilityRepository, createDemoMemoryCatalogRepository } from '../src/lib/demo-memory-repositories.ts';
import { createDemoBrandRepositories } from '../src/lib/demo-brand-repositories.ts';
import { createDemoAdminExplorer } from '../src/lib/demo-admin-explorer.ts';
import { ChatSendRejectedError, ChatSessionChangedError, type ChatMentionChoice } from '../src/lib/live-chat.ts';
import { FilesSessionChangedError, FilesWriteError } from '../src/lib/workspace-files.ts';
import { WikiSessionChangedError, WikiWriteError } from '../src/lib/wiki.ts';
import { MemoryCapabilitySessionError, MemoryCapabilityWriteError } from '../src/lib/memory-capability.ts';
import { MemoryCatalogSessionError, parseSavedMemory } from '../src/lib/memory-catalog.ts';
import { MemoryCreationError } from '../src/lib/memory-creation.ts';
import { BrandSessionError, BrandWriteError } from '../src/lib/brand-assets.ts';
import { BrandProfileWriteError } from '../src/lib/brand-profile.ts';

test('demo chat repository supports live timeline, artifact isolation, regeneration, stop, ordering, and retirement', async () => {
  const controller = new AbortController();
  const repo = createDemoChatRepository('demo:default');
  const page = await repo.list(controller.signal);
  assert.equal(page.conversations.length, 2);
  assert.equal(page.agents?.length, 2);

  const models = await repo.models!(controller.signal);
  assert.ok(models.length >= 2);
  assert.ok(models[0]!.reasoningEfforts.length > 0);

  const mentions = await repo.mentions!('avery', 'launch', controller.signal);
  assert.ok((mentions as readonly ChatMentionChoice[]).some(item => item.label === 'Launch Plan'));

  const file = new File(['hello'], 'notes.txt', { type: 'text/plain' });
  const uploaded = await repo.files!.upload(file, { agentId: 'avery' }, controller.signal);
  assert.equal(uploaded.status, 'ready');
  assert.deepEqual(await repo.files!.status(uploaded.id, 'avery', controller.signal), uploaded);

  const research = await repo.load('research', controller.signal);
  const researchAssistant = research.entries.find(entry => entry.kind === 'assistant');
  assert.ok(researchAssistant?.timeline?.some(item => item.kind === 'call'));
  const artifactRef = researchAssistant?.artifacts?.[0];
  assert.ok(artifactRef);
  const artifact = await repo.artifact!('research', artifactRef.id, controller.signal);
  assert.equal(artifact.type, 'report');
  await assert.rejects(() => repo.artifact!('delivery', artifactRef.id, controller.signal), /Artifact unavailable/);

  await assert.rejects(
    () => repo.send('missing', 'Hello', { messageId: 'm0', agentId: 'avery', create: false, signal: controller.signal }, () => {}, () => {}),
    ChatSendRejectedError,
  );

  let accepted = false;
  let stopFn: (() => Promise<void>) | undefined;
  const sendPromise = repo.send(
    'new-conv',
    'Draft a plan',
    { messageId: 'msg-1', agentId: 'avery', create: true, signal: controller.signal, onAccepted: () => { accepted = true; } },
    () => {},
    stop => { stopFn = stop; },
  );
  assert.equal(accepted, true);
  assert.ok(stopFn);
  await assert.rejects(
    () => repo.send('new-conv', 'Overlap', { messageId: 'msg-overlap', agentId: 'avery', create: false, signal: controller.signal }, () => {}, () => {}),
    ChatSendRejectedError,
  );
  await stopFn();
  const stopped = await sendPromise;
  assert.equal(stopped.conversation.title, 'Draft a plan');
  assert.equal(stopped.conversation.active, false);
  const stoppedTool = stopped.entries.find(entry => entry.kind === 'tool');
  assert.equal(stoppedTool?.status, 'cancelled');
  assert.equal(stoppedTool?.text, '');
  assert.equal(stopped.entries.some(entry => entry.kind === 'agent'), false);

  const updatedList = await repo.list(controller.signal);
  assert.equal(updatedList.conversations[0]?.id, 'new-conv');

  let stopRegen: (() => Promise<void>) | undefined;
  const regenPromise = repo.send(
    'new-conv',
    'Draft a plan',
    { messageId: 'msg-2', agentId: 'avery', create: false, regenerateAfter: 'msg-1', signal: controller.signal },
    () => {},
    stop => { stopRegen = stop; },
  );
  await stopRegen!();
  const regened = await regenPromise;
  assert.equal(regened.entries.filter(entry => entry.kind === 'user').length, 1);

  const midStream = repo.send(
    'delivery',
    'Will retire',
    { messageId: 'msg-3', agentId: 'avery', create: false, signal: controller.signal },
    () => {},
    () => {},
  );
  repo.retire();
  await assert.rejects(() => midStream, ChatSessionChangedError);
  await assert.rejects(() => repo.list(controller.signal), ChatSessionChangedError);
});

test('demo Files repository enforces policy, identity, newest-first order, and retirement', async () => {
  const signal = new AbortController().signal;
  const filesRepo = createDemoWorkspaceFilesRepository('demo:default');
  const initialFiles = await filesRepo.list({ query: '', type: '', size: '', offset: -5 }, signal);
  assert.equal(initialFiles.offset, 0);
  assert.ok(initialFiles.files.length >= 3);

  await assert.rejects(() => filesRepo.upload(new File(['bin'], 'README'), signal), FilesWriteError);
  await assert.rejects(() => filesRepo.upload(new File(['secret'], '.env'), signal), FilesWriteError);

  const uploaded = await filesRepo.upload(new File(['abc'], 'extra.txt', { type: 'text/plain' }), signal);
  const afterUpload = await filesRepo.list({ query: '', type: '.txt', size: 'small', offset: 0 }, signal);
  assert.equal(afterUpload.files[0]?.id, uploaded.id);
  assert.equal((await filesRepo.read(uploaded.id, signal))?.text, 'abc');
  assert.equal((await filesRepo.inspect(uploaded.id, signal))?.name, 'extra.txt');
  await assert.rejects(() => filesRepo.remove({ ...uploaded, name: 'wrong.txt' }, signal), FilesWriteError);
  await filesRepo.remove(uploaded, signal);
  assert.equal(await filesRepo.read(uploaded.id, signal), null);

  filesRepo.retire();
  await assert.rejects(() => filesRepo.list({ query: '', type: '', size: '', offset: 0 }, signal), FilesSessionChangedError);
});

test('demo Wiki repository enforces conflicts, matching search snippets, and retirement', async () => {
  const signal = new AbortController().signal;
  const wikiRepo = createDemoWikiRepository('demo:default');
  const wikiList = await wikiRepo.list('escalation', null, signal);
  assert.ok(wikiList.entries.some(entry => entry.snippet?.toLocaleLowerCase().includes('escalation')));

  await wikiRepo.save(null, { path: 'notes/demo.md', content: '# Demo\n\nSecond line' }, signal);
  await assert.rejects(() => wikiRepo.save(null, { path: 'notes/demo.md', content: '# Duplicate' }, signal), WikiWriteError);
  const saved = (await wikiRepo.read('notes/demo.md', signal))!;
  await assert.rejects(() => wikiRepo.save({ ...saved, updated_at: '2000-01-01T00:00:00Z' }, { path: saved.path, content: '# Stale' }, signal), WikiWriteError);
  await wikiRepo.save(saved, { path: saved.path, content: '# Updated' }, signal);
  const updated = (await wikiRepo.read('notes/demo.md', signal))!;
  await assert.rejects(() => wikiRepo.remove(saved, signal), WikiWriteError);
  await wikiRepo.remove(updated, signal);
  assert.equal(await wikiRepo.read('notes/demo.md', signal), null);

  wikiRepo.retire();
  await assert.rejects(() => wikiRepo.list('', null, signal), WikiSessionChangedError);
});

test('demo Memory repositories preserve verbatim content, validate drafts, check conflicts, and retire', async () => {
  const signal = new AbortController().signal;
  const memCap = createDemoMemoryCapabilityRepository('demo:default');
  assert.equal(await memCap.read(signal), true);
  await assert.rejects(() => memCap.write(false, true, signal), MemoryCapabilityWriteError);
  assert.equal(await memCap.write(true, false, signal), false);
  memCap.retire();
  await assert.rejects(() => memCap.read(signal), MemoryCapabilitySessionError);

  const memCat = createDemoMemoryCatalogRepository('demo:default');
  const memPage = await memCat.list({ scope: 'all', kind: null }, null, signal);
  assert.ok(memPage.memories.length >= 3);
  for (const memory of memPage.memories) assert.doesNotThrow(() => parseSavedMemory(memory));

  await assert.rejects(() => memCat.create!({ kind: 'core', content: '   ' }, signal), MemoryCreationError);
  const contentWithWhitespace = '  Remember this line\n';
  const created = await memCat.create!({ kind: 'core', content: contentWithWhitespace }, signal);
  assert.equal(created.current?.content, contentWithWhitespace);
  const latest = await memCat.list({ scope: 'user', kind: null }, null, signal);
  assert.equal(latest.memories[0]?.id, created.receipt.id);
  const changedRemove = await memCat.remove!({ ...created.receipt, content: 'stale' }, signal);
  assert.equal(changedRemove.state, 'changed');
  assert.deepEqual(await memCat.remove!(created.receipt, signal), { state: 'absent' });

  memCat.retire();
  await assert.rejects(() => memCat.list({ scope: 'user', kind: null }, null, signal), MemoryCatalogSessionError);
});

test('demo Brand repositories distinguish regenerate from reset, enforce conflicts, and retire', async () => {
  const signal = new AbortController().signal;
  const brand = createDemoBrandRepositories('demo:default');
  const initialAssets = await brand.assets.read(signal);
  const initialProfile = await brand.profile.read(signal);
  assert.ok(initialProfile.version && Number.isFinite(Date.parse(initialProfile.version)));
  assert.equal(initialProfile.values.company_name, 'Atlas');

  const resetProfile = await brand.profile.replace('reset', initialProfile, signal);
  assert.equal(resetProfile.values.company_name, null);
  assert.notEqual(resetProfile.version, initialProfile.version);

  await assert.rejects(
    () => brand.profile.save(initialProfile, resetProfile.values, signal),
    BrandProfileWriteError,
  );

  const updatedAssets = await brand.assets.write(initialAssets, {
    website_url: 'https://nebula.example.com',
    favicon_url: null,
    logo_url: null,
    icon_url: null,
  }, signal);
  await assert.rejects(() => brand.assets.write(initialAssets, updatedAssets, signal), BrandWriteError);

  const regenerated = await brand.profile.replace('regenerate', resetProfile, signal);
  assert.equal(regenerated.values.company_name, 'Nebula');
  assert.equal(regenerated.website, 'https://nebula.example.com');

  await brand.assets.write(updatedAssets, { ...updatedAssets, website_url: null }, signal);
  await assert.rejects(() => brand.profile.replace('regenerate', regenerated, signal), BrandProfileWriteError);

  brand.assets.retire();
  brand.profile.retire();
  await assert.rejects(() => brand.assets.read(signal), BrandSessionError);
  await assert.rejects(() => brand.profile.read(signal), BrandSessionError);
});

test('demo Explorer returns recorded scope, info, respects ownerIds precedence, and honors aborts', async () => {
  const signal = new AbortController().signal;
  const stubLab = {
    mode: 'demo' as const,
    async listExperiments() { return []; },
    async listConversations() {
      return [
        {
          id: 'workspace-invite',
          title: 'Inviting a teammate',
          owner: 'Maya Chen',
          agent: 'Avery',
          feedback: 'Positive' as const,
          updated: '2026-11-18T12:00:00Z',
          turns: [{ prompt: 'How do I invite someone?', lanes: [{ name: 'Avery', content: 'Open settings.', feedback: 'Positive' as const }] }],
        },
      ];
    },
  };
  const explorer = createDemoAdminExplorer(stubLab);
  const auth = await explorer.authorize(signal);
  const mayaOwnerId = [...(auth.previewOwners ?? [])].find(([, name]) => name === 'Maya Chen')?.[0];
  assert.match(mayaOwnerId ?? '', /^afp:v1:human:/);

  const info = await explorer.info!('workspace-invite', signal);
  assert.equal(info.ownerId, mayaOwnerId);

  const list = await explorer.list(
    { topicId: null, ownerIds: ['Maya Chen'], legacyOwner: 'Jordan Lee', feedback: null, createdFrom: null, createdBefore: null },
    null,
    signal,
  );
  assert.equal(list.rows.length, 1);
  assert.equal(list.rows[0]?.scope.status, 'recorded');

  const aborted = new AbortController();
  aborted.abort();
  await assert.rejects(() => explorer.authorize(aborted.signal));
  await assert.rejects(() => explorer.assignments!(['workspace-invite'], aborted.signal));
});
