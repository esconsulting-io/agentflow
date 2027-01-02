import { expectFocusFill } from './focus-fill';
import { startupStatus } from './startup-status';
import type { ModelPickerElement } from '@es-agentflow/acorn-ui-elements';
import { openChatAttachmentFileChooser } from './upload-dialogs';
import {expect,test,type Page} from '@playwright/test';
import {runCancellationPath, sdkChatApi} from '../fixtures/sdk-chat-api';
import {connectLiveChat, waitForChatComposer} from './chat-live-fixture';
import {modelInfo, setCreationModels} from '../fixtures/sdk/create';
import {savedChatId,uploadedChatFileId} from '../fixtures/sdk-chat-api';
import {resourceAuthor} from '../fixtures/resource-author';
const cleanup:(()=>Promise<void>)[]=[],errors=new WeakMap<Page,string[]>();
test.beforeEach(({page})=>{const entries:string[]=[];errors.set(page,entries);page.on('pageerror',error=>entries.push(error.message));page.on('console',message=>{if(message.type()==='warning'&&message.text().startsWith('acorn-'))entries.push(message.text());});});
test.afterEach(async({page})=>{for(const close of cleanup.splice(0))await close();expect(errors.get(page)).toEqual([]);});
const message=(page:Page)=>page.getByRole('textbox',{name:'Message',exact:true});
function pauseModelCatalog(wire: ReturnType<typeof sdkChatApi>) {
 const fetcher = wire.fetcher;
 let release!: () => void;
 const pending = new Promise<void>(resolve => { release = resolve; });
 wire.fetcher = async (input, init) => {
  const url = new URL(input instanceof Request ? input.url : input);
  if (url.pathname.endsWith('/api/v1/models')) await pending;
  return fetcher(input, init);
 };
 return release;
}
async function openSavedConversation(page: Page, name: string) {
 const row = page.getByRole('list', { name: 'Conversations', exact: true }).getByRole('button', { name, exact: true });
 const back = page.getByRole('button', { name: 'Back to chats', exact: true });
 await expect(row.or(back).first()).toBeVisible();
 if (!await row.isVisible()) await back.click();
 await row.click();
}

test('renames a saved conversation with the shared footer and retains edits for retry', async ({ context, page }) => {
 const wire = sdkChatApi();
 const saved = wire.conversations.get(savedChatId)!;
 const originalTitle = 'Saved conversation';
 const updatedTitle = 'December release planning';
 const renameRequests: string[] = [];
 let rejectFirstSave!: () => void;
 const firstSave = new Promise<void>(resolve => { rejectFirstSave = resolve; });
 const fetcher = wire.fetcher;
 wire.fetcher = async (input, init) => {
  const url = new URL(input instanceof Request ? input.url : input);
  if (init?.method !== 'PATCH' || !url.pathname.endsWith(`/conversations/${savedChatId}`)) return fetcher(input, init);
  const { title } = JSON.parse(String(init.body)) as { title: string };
  renameRequests.push(title);
  if (renameRequests.length === 1) {
   await firstSave;
   return Response.json({ detail: 'Could not save the conversation title' }, { status: 422 });
  }
  saved.title = title;
  return Response.json(saved);
 };
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 const actions = page.getByRole('button', { name: 'Conversation actions', exact: true });
 const dialog = page.getByRole('dialog', { name: 'Rename conversation', exact: true });
 const field = dialog.getByRole('textbox', { name: 'Conversation name', exact: true });
 const dismiss = dialog.getByRole('button', { name: 'Close rename dialog', exact: true });
 const save = dialog.getByRole('button', { name: 'Save', exact: true });
 const conversation = (name: string) => page.getByRole('list', { name: 'Conversations' }).getByRole('button', { name, exact: true });
 async function openRename() {
  await actions.click();
  await page.getByRole('menuitem', { name: 'Rename conversation', exact: true }).click();
  await expect(field).toBeFocused();
  await expect(field).toHaveValue(originalTitle);
 }

 await openRename();
 await expect(dialog.getByRole('button')).toHaveCount(2);
 await expect(dialog.locator('header').getByRole('button', { name: 'Close rename dialog' })).toBeVisible();
 await expect(dialog.locator(':scope > footer').getByRole('button', { name: 'Save' })).toBeVisible();
 await field.fill('   ');
 await expect(save).toBeDisabled();
 await field.fill('Discard this title');
 await dismiss.click();
 const confirmation = page.getByRole('alertdialog', { name: 'Discard name change?' });
 await expect(confirmation.getByRole('button', { name: 'Keep editing' })).toBeFocused();
 await confirmation.getByRole('button', { name: 'Discard changes' }).click();
 await expect(dialog).toBeHidden();
 await expect(actions).toBeFocused();

 await openRename();
 await field.fill('Discard this too');
 await page.keyboard.press('Escape');
 await confirmation.getByRole('button', { name: 'Keep editing' }).click();
 await expect(field).toBeFocused();
 await expect(field).toHaveValue('Discard this too');
 await page.keyboard.press('Escape');
 await confirmation.getByRole('button', { name: 'Discard changes' }).click();
 await expect(dialog).toBeHidden();
 await expect(actions).toBeFocused();
 await expect(conversation(originalTitle)).toBeVisible();
 expect(renameRequests).toEqual([]);

 await openRename();
 await field.fill(`  ${updatedTitle}  `);
 await save.click();
 await expect(save).toBeDisabled();
 await expect(dismiss).toBeDisabled();
 await page.keyboard.press('Escape');
 await expect(dialog).toBeVisible();
 rejectFirstSave();
 await expect(dialog.getByText('Couldn’t rename this conversation. Try again.', { exact: true })).toBeVisible();
 await expect(field).toHaveValue(`  ${updatedTitle}  `);
 await expect(save).toBeEnabled();
 await field.press('Enter');
 await expect(dialog).toBeHidden();
 await expect(actions).toBeFocused();
 await expect(conversation(updatedTitle)).toBeVisible();
 expect(renameRequests).toEqual([updatedTitle, updatedTitle]);
 const reloaded = await page.reload();
 expect(reloaded?.ok()).toBe(true);
 await expect(conversation(updatedTitle)).toBeVisible();
});

test('the rename dialog saves through the footer and the name field', async ({ context, page }) => {
 const wire = sdkChatApi();
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await openSavedConversation(page, 'Saved conversation');
 const actions = page.getByRole('button', { name: 'Conversation actions', exact: true });
 const dialog = page.getByRole('dialog', { name: 'Rename conversation', exact: true });
 const title = dialog.getByRole('textbox', { name: 'Conversation name', exact: true });
 for (const [name, submit] of [
  ['Friday planning', () => dialog.getByRole('button', { name: 'Save', exact: true }).click()],
  ['Monday planning', () => title.press('Enter')],
 ] as const) {
  await actions.click();
  await page.getByRole('menuitem', { name: 'Rename conversation', exact: true }).click();
  await expect(title).toBeFocused();
  await title.fill(name);
  await submit();
  await expect(dialog).toBeHidden();
  await expect(actions).toBeFocused();
  expect(wire.conversations.get(savedChatId)?.title).toBe(name);
 }
});

test('saved SDK tool calls open under the agent title while the reply stays visible', async ({ context, page }) => {
 const wire = sdkChatApi();
 wire.messages.set(savedChatId, [
  { id: 'saved-user', role: 'user', content: 'Check the project notes' },
  { id: 'saved-tool', role: 'tool', content: 'The notes list two dates.', tool_name: 'Read project notes', call_id: 'notes-call', parent_call_id: 'saved-root', status: 'completed' },
  {
   id: 'saved-answer', role: 'assistant', call_id: 'saved-root', status: 'completed',
   content: 'Two dates need confirmation.\n\n## Dates\n\n- Review on Monday\n  - Confirm the time\n\n1. Check the `calendar`',
  },
 ]);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 const turn = page.locator('acorn-main-agent-turn');
 const title = turn.locator('acorn-disclosure[data-acorn-timeline-region="agent-title-toggle"] summary').filter({ hasText: 'SDK Coordinator' });
 const answer = turn.getByText('Two dates need confirmation.', { exact: true });
 const tool = turn.locator('acorn-tool-call-reader');
 await expect(answer).toBeVisible({ timeout: 15_000 });
 const chat = page.locator('.acorn-chat-workflow--workspace:visible');
 await expect(chat).toHaveCSS('background-color', 'rgb(248, 249, 250)');
 await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
 await expect(chat).toHaveCSS('background-color', 'rgb(30, 30, 33)');
 await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
 await expect(chat).toHaveCSS('background-color', 'rgb(248, 249, 250)');
 await expect(chat.locator('.acorn-chat-workflow__composer-frame')).toHaveCSS('background-color', 'rgb(255, 255, 255)');
 await expect(chat.locator('[data-acorn-message-bubble]')).toHaveCSS('background-color', 'rgb(241, 243, 245)');
 await expect(answer).toHaveCSS('color', 'rgb(17, 24, 39)');
 await expect(chat.getByText('Check the project notes', { exact: true })).toHaveCSS('font-size', '14px');
 await expect(answer).toHaveCSS('font-size', '14px');
 const markdown = turn.locator('acorn-markdown');
 const listItems = await markdown.getByRole('listitem').all();
 expect(listItems).toHaveLength(3);
 for (const item of listItems) await expect(item).toHaveCSS('font-size', '14px');
 await expect(markdown.getByText('calendar', { exact: true })).toHaveCSS('font-size', '14px');
 const heading = markdown.getByRole('heading', { name: 'Dates', exact: true });
 await expect(heading).toBeVisible();
 expect(await heading.evaluate(el => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThan(14);
 await expect(tool).toBeAttached();
 await expect(tool).toBeHidden();
 await title.press('Enter');
 await expect(tool.locator('summary').filter({ hasText: 'Read project notes' })).toBeVisible();
 await title.press('Space');
 await expect(tool).toBeHidden();
 await expect(answer).toBeVisible();
});
test('message spacing handles long prompts, nested code and reply boundaries', async ({ context, page }) => {
 const wire = sdkChatApi();
 const prompt = 'Please share the release checklist. '.repeat(16) + 'Reference: ' + 'x'.repeat(100);
 const code = (content: string) => ['```text', content, '```'].join('\n');
 const quote = (content: string) => code(content).split('\n').map(line => '> ' + line).join('\n');
 wire.messages.set(savedChatId, [
  { id: 'spacing-user', role: 'user', content: prompt },
  { id: 'spacing-reply', role: 'assistant', call_id: 'spacing-turn', status: 'completed', content: [
   code('Release checklist'),
   'Start by confirming the review owners.',
   '- Check the release notes\n- Verify the rollout steps',
   'Then record the results.',
   '1. Confirm the results\n2. Notify the owner',
   quote('Verification: complete'),
   'Publish once the owner signs off.',
   code('Publication: pending'),
  ].join('\n\n') },
  { id: 'short-user', role: 'user', content: 'What should I record for Support?' },
  { id: 'short-reply', role: 'assistant', call_id: 'short-turn', status: 'completed', content: quote('Support notified: yes') },
 ]);
 await page.setViewportSize({ width: 1440, height: 1000 });
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 const transcript = page.locator('acorn-message-scroller:visible');
 const messageBubble = transcript.locator('[data-acorn-message-bubble]').filter({ hasText: prompt });
 const reply = transcript.locator('[data-acorn-markdown-body]').filter({ hasText: 'Release checklist' });
 const terminalQuote = transcript.locator('acorn-code-viewer').filter({ hasText: 'Support notified: yes' });
 await expect(messageBubble).toHaveCSS('width', '600px');
 await expect(messageBubble.locator('[data-acorn-message-parts]')).toHaveCSS('line-height', '24.5px');
 await expect(reply.getByText('Start by confirming the review owners.')).toHaveCSS('line-height', '24.5px');
 const codeBlock = reply.locator('pre').first();
 await expect(codeBlock).toHaveCSS('font-size', '13px');
 await expect(codeBlock).toHaveCSS('line-height', '22.75px');
 for (const width of [1440, 390]) {
  await page.setViewportSize({ width, height: 1000 });
  const gaps = await reply.evaluate(body => {
   const betweenBlocks = (selector: string) => {
    const block = body.querySelector(selector)!;
    return block.getBoundingClientRect().top - block.previousElementSibling!.getBoundingClientRect().bottom;
   };
   const finalCode = body.lastElementChild!;
   return {
    openingGap: body.firstElementChild!.getBoundingClientRect().top - body.getBoundingClientRect().top,
    afterOpeningCode: betweenBlocks('acorn-code-viewer + p'),
    aboveBullets: betweenBlocks('p + ul'),
    aboveNumbers: betweenBlocks('p + ol'),
    aboveQuote: betweenBlocks('ol + blockquote'),
    afterNestedCode: betweenBlocks('blockquote + p'),
    afterClosingCode: body.getBoundingClientRect().bottom - finalCode.getBoundingClientRect().bottom,
   };
  });
  expect(gaps).toEqual({ openingGap: expect.closeTo(0), afterOpeningCode: expect.closeTo(16), aboveBullets: expect.closeTo(8),
   aboveNumbers: expect.closeTo(8), aboveQuote: expect.closeTo(16), afterNestedCode: expect.closeTo(16), afterClosingCode: expect.closeTo(0) });
  await expect(terminalQuote).toHaveCSS('margin-block-end', '0px');
  expect(await messageBubble.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
  expect(await transcript.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
 }
});
test('the Acorn Composer submits the accepted upload and chosen model through the SDK', async ({ context, page }) => {
 const wire = sdkChatApi();
 wire.enableAttachments();
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'model-default' } });
 setCreationModels(wire.base.core.state, [
  { ...modelInfo('model-ready', { name: 'Ready model' }), provider: 'openai' },
  modelInfo('model-default', { name: 'Agent default model' }),
  modelInfo('openai/gpt-5.5-pro', { name: 'GPT-5.5 Pro', providerAccessible: false }),
 ]);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await waitForChatComposer(page);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 const modelPicker = page.locator('acorn-model-picker');
 await modelPicker.getByRole('button', { name: 'Model: Agent default model', exact: true }).click();
 await page.getByRole('button', { name: /^Model / }).click();
 const readyOption = page.getByRole('option', { name: 'Ready model', exact: true });
 await expect(page.getByRole('option', { name: /GPT-5.5 Pro/ })).toHaveCount(0);
 await expect(readyOption.locator('svg use[href$="#openai"]')).toBeVisible();
 await readyOption.click();
 await page.keyboard.press('Escape');
 await expect(page.getByRole('button', { name: 'Model: Ready model', exact: true }).locator('acorn-model-chip svg')).toBeVisible();
 await page.getByRole('button', { name: 'Add to message', exact: true }).click();
 const chooser = await openChatAttachmentFileChooser(page);
 await chooser.setFiles({name:'notes.txt',mimeType:'text/plain',buffer:Buffer.from('Test notes')});
 await expect(page.getByText('notes.txt', { exact: true })).toBeVisible();
 await expect(page.locator('acorn-composer').getByText('notes.txt', { exact: true })).toHaveCSS('font-size', '13px');
 await expect(page.locator('acorn-composer [data-acorn-file-image]')).toBeVisible();
 await page.getByRole('link', { name: 'Agent Configuration', exact: true }).click();
 await expect(page.getByRole('button', { name: 'Discard drafts and leave', exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'Keep chatting', exact: true }).click();
 await expect(page.getByText('notes.txt', { exact: true })).toBeVisible();
 const inspect = page.getByRole('button', { name: /Inspect.*notes\.txt/ });
 await expect(inspect).toBeVisible();
 const filename = page.locator('acorn-attachment-picker').getByText('notes.txt', { exact: true });
 const box = (await filename.boundingBox())!;
 await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
 const draftHeading = page.getByRole('heading', { name: 'notes.txt', exact: true });
 await expect(draftHeading.locator('xpath=ancestor::acorn-split-layout[1]')).toHaveJSProperty('view', 'split');
 await expect(page.getByText('Test notes', { exact: true })).toBeVisible();
 await expect(page.getByRole('button', { name: 'Download file', exact: true })).toBeEnabled();
 await page.getByRole('button', { name: 'Close file preview', exact: true }).click();
 await expect(inspect).toBeFocused();
 await message(page).fill('Read the attached notes');
 await page.getByRole('button', { name: 'Send', exact: true }).click();
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 const upload = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/attachments'));
 expect(upload?.body).toMatchObject({filename:'notes.txt',conversation_id:savedChatId});
 const send = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
 expect(send?.body).toMatchObject({attachment_ids:[uploadedChatFileId],model:'model-ready'});
 await expect(page.getByRole('button', { name: 'Model: Ready model', exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'New conversation', exact: true }).click();
 await expect(page.getByRole('button', { name: 'Model: Agent default model', exact: true })).toBeVisible();
});

test('sending hides the attachment preview while retaining the file for a rejected send', async ({ context, page }, info) => {
 const wire = sdkChatApi();
 wire.enableAttachments();
 const fetcher = wire.fetcher;
 let releaseSend!: () => void;
 const pendingSend = new Promise<void>(resolve => { releaseSend = resolve; });
 let rejectNextSend = false;
 wire.fetcher = async (input, init) => {
  const path = new URL(input instanceof Request ? input.url : input).pathname;
  if (rejectNextSend && init?.method === 'POST' && path.endsWith('/chat')) {
   rejectNextSend = false;
   await pendingSend;
   return Response.json({ detail: 'The message was rejected.' }, { status: 422 });
  }
  return fetcher(input, init);
 };
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 try {
  await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Add to message', exact: true }).click();
  const chooser = await openChatAttachmentFileChooser(page);
  await chooser.setFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('The review is on Monday.') });
  const attachment = page.getByRole('button', { name: /Inspect.*notes\.txt/ });
  const preview = page.getByText('The review is on Monday.', { exact: true });
  await message(page).fill('Please review the attached notes.');
  await attachment.click();
  await expect(preview).toBeVisible();
  const send = page.getByRole('button', { name: 'Send', exact: true });
  rejectNextSend = true;
  await send.click();
  const sentMessage = page.locator('acorn-user-message-item').filter({ hasText: 'Please review the attached notes.' });
  const sentFile = sentMessage.getByRole('button', { name: 'Open notes.txt', exact: true });
  await expect(sentFile).toBeVisible();
  await sentFile.hover();
  await expect(sentMessage.locator('acorn-tooltip > [slot=content]')).toBeEmpty();
  try {
   await expect(preview).toBeHidden({ timeout: 2_000 });
   await expect(attachment).toBeHidden({ timeout: 2_000 });
  } catch (error) {
   await page.screenshot({ path: info.outputPath('attachment-after-send.png') });
   throw error;
  }
  releaseSend();
  await expect(page.locator('acorn-inline-alert').getByText('The message could not be sent. Your draft has been retained.', { exact: true })).toBeVisible();
  await expect(attachment).toBeVisible();
  await expect(sentFile).toBeHidden();
  await expect(message(page)).toHaveText('Please review the attached notes.');

  await send.click();
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
  await expect(attachment).toBeHidden();
  await expect(sentFile).toBeVisible();
  await expect(message(page)).toBeEmpty();
  const sent = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
  expect(sent?.body.attachment_ids).toEqual([uploadedChatFileId]);
  expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/attachments'))).toHaveLength(1);
 } finally {
  releaseSend();
 }
});

test('a HEIC attachment stays usable when the thumbnail cannot render', async ({ context, page }) => {
 const wire = sdkChatApi();
 wire.enableAttachments();
 const name = 'site-photo.heic';
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 const composer = page.locator('acorn-composer:visible');
 await composer.getByRole('textbox', { name: 'Message' }).fill('Review this photo.');
 await composer.getByRole('button', { name: 'Add to message', exact: true }).click();
 const chooser = await openChatAttachmentFileChooser(page);
 await chooser.setFiles({ name, mimeType: 'image/heic', buffer: Buffer.from('HEIC fixture') });
 const inspect = composer.getByRole('button', { name: 'Inspect ' + name });
 await expect(inspect).toBeVisible();
 await inspect.click();
 await expect(page.getByRole('button', { name: 'Download file' })).toBeEnabled();
 await page.getByRole('button', { name: 'Close file preview' }).click();
 await composer.getByRole('button', { name: 'Send', exact: true }).click();
 await expect(page.getByRole('button', { name: 'Open ' + name })).toBeVisible();
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 await page.reload();
 const saved = page.getByRole('button', { name: 'Open ' + name });
 await saved.click();
 await expect(page.getByRole('button', { name: 'Download file' })).toBeEnabled();
});

test('a staged file that is still processing can be checked before sending', async ({ context, page }) => {
 const wire = sdkChatApi();
 wire.enableAttachments();
 const fetch = wire.fetcher;
 const name = 'processing-notes.txt';
 let statusChecks = 0;
 wire.fetcher = async (input, init) => {
  const path = new URL(input instanceof Request ? input.url : input).pathname;
  if (init?.method === 'POST' && path.endsWith('/attachments')) {
   const response = await fetch(input, init);
   return Response.json({ ...await response.json(), processing_status: 'processing' }, { status: response.status });
  }
  if (init?.method === 'GET' && path.endsWith('/attachments/' + uploadedChatFileId)) {
   statusChecks++;
   return Response.json({
    metadata: { file_id: uploadedChatFileId, original_name: name, file_type: 'text/plain',
      file_size: 11, processing_status: statusChecks === 1 ? 'processing' : 'ready' },
    content: { text_preview: 'Draft notes', full_text_length: 11 },
   });
  }
  return fetch(input, init);
 };
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 const composer = page.locator('acorn-composer:visible');
 await composer.getByRole('textbox', { name: 'Message' }).fill('Review these notes.');
 await composer.getByRole('button', { name: 'Add to message', exact: true }).click();
 const chooser = await openChatAttachmentFileChooser(page);
 await chooser.setFiles({ name, mimeType: 'text/plain', buffer: Buffer.from('Draft notes') });
 const retry = composer.getByRole('button', { name: 'Retry ' + name });
 const send = composer.getByRole('button', { name: 'Send', exact: true });
 await expect(retry).toBeVisible();
 await expect(send).toBeDisabled();
 await retry.click();
 await expect.poll(() => statusChecks).toBe(1);
 await expect(retry).toBeVisible();
 await expect(send).toBeDisabled();
 await retry.click();
 await expect(send).toBeEnabled();
 await send.click();
 await expect(page.getByRole('button', { name: 'Open ' + name })).toBeVisible();
 expect(statusChecks).toBe(2);
});

test('sent files and image thumbnails reopen from saved messages', async ({ context, page }) => {
 const fileName = 'Launch notes — Production readiness and rollback plan.txt';
 const imageName = 'Site plan — Staging and launch coverage.png';
 const wire = sdkChatApi();
 wire.enableAttachments();
 await page.setViewportSize({ width: 1440, height: 900 });
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'Add to message', exact: true }).click();
 const chooser = await openChatAttachmentFileChooser(page);
 await chooser.setFiles([
  { name: fileName, mimeType: 'text/plain', buffer: Buffer.from('Confirm the rollout on Monday.') },
  { name: imageName, mimeType: 'image/png', buffer: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9sAAAAASUVORK5CYII=', 'base64') },
 ]);
 const inspectImage = page.getByRole('button', { name: 'Inspect ' + imageName, exact: true });
 await inspectImage.press('Enter');
 await expect(page.locator('acorn-document-reader').getByRole('img', { name: imageName, exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'Close file preview', exact: true }).click();
 await expect(inspectImage).toBeFocused();
 await page.getByRole('button', { name: 'Send', exact: true }).click();
 const userMessage = page.locator('acorn-user-message-item').filter({ has: page.getByRole('button', { name: 'Open ' + fileName, exact: true }) });
 const file = userMessage.getByRole('button', { name: 'Open ' + fileName, exact: true });
 const image = userMessage.getByRole('button', { name: 'Open ' + imageName, exact: true });
 await expect(file).toBeVisible();
 await expect(image.locator('img')).toBeVisible();
 const fileBox = (await file.boundingBox())!;
 const imageBox = (await image.boundingBox())!;
 const messageBox = (await userMessage.boundingBox())!;
 expect(fileBox.width).toBeLessThanOrEqual(messageBox.width);
 expect(imageBox.width).toBeLessThanOrEqual(messageBox.width);
 expect(imageBox.height).toBeGreaterThan(0);
 expect(imageBox.width).toBeLessThanOrEqual(200);
 await expect(file.locator('[data-acorn-file-type]')).toHaveText('TXT');
 await expect(file.locator('bdi')).toHaveCount(0);
 const tooltip = userMessage.getByRole('tooltip');
 await file.hover();
 await expect(tooltip).toHaveText(fileName);
 await page.keyboard.press('Escape');
 await expect(tooltip).toBeHidden();
 const caption = image.locator('[data-acorn-file-identity]');
 await expect(caption).toHaveCSS('opacity', '0');
 await image.hover();
 await expect(caption).toHaveCSS('opacity', '1');
 await expect(tooltip).toHaveText(imageName);
 const surface = await caption.evaluate(node => {
   const sample = document.createElement('span');
   sample.style.background = 'var(--acorn-bg-surface)';
   node.append(sample);
   const color = getComputedStyle(sample).backgroundColor;
   sample.remove();
   return color;
 });
 await expect(caption).toHaveCSS('background-color', surface);
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 await expect(userMessage.getByText('No message content was supplied.')).toBeHidden();

 for (const entry of wire.messages.get(savedChatId) ?? []) {
  for (const attachment of (entry.attachments as Record<string, unknown>[] | undefined) ?? []) {
   if (attachment.original_name === imageName) attachment.file_type = 'application/octet-stream';
  }
 }
 await page.reload();
 await expect(image.locator('img')).toBeVisible();
 await file.focus();
 await expect(tooltip).toHaveText(fileName);
 await file.press('Enter');
 const heading = page.getByRole('heading', { name: fileName, exact: true });
 await expect(heading).toBeFocused();
 const layout = heading.locator('xpath=ancestor::acorn-split-layout[1]');
 await expect(layout).toHaveJSProperty('view', 'split');
 await expect(userMessage).toBeInViewport();
 await expect(page.getByText('Confirm the rollout on Monday.', { exact: true })).toBeVisible();
 await expect(page.getByRole('button', { name: 'Download file', exact: true })).toBeEnabled();
 await page.getByRole('button', { name: 'Close file preview', exact: true }).click();
 await expect(file).toBeFocused();
 await image.click();
 await expect(layout).toHaveCount(0);
 const imageHeading = page.getByRole('heading', { name: imageName, exact: true });
 await expect(imageHeading.locator('xpath=ancestor::acorn-split-layout[1]')).toHaveJSProperty('view', 'split');
 await expect(page.locator('acorn-document-reader').getByRole('img', { name: imageName, exact: true })).toBeVisible();
 const messageId = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'))?.body.message_id;
 const downloads = wire.calls.filter(call => call.path.endsWith('/download'));
 expect(downloads).toHaveLength(2);
 expect(downloads.every(call => new URLSearchParams(call.query).get('message_id') === messageId)).toBe(true);
});

test('Chat keeps model availability loading inside the disabled composer picker', async ({ context, page }) => {
 const wire = sdkChatApi();
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'model-default' } });
 setCreationModels(wire.base.core.state, [modelInfo('model-default', { name: 'Agent default model' })]);
 const release = pauseModelCatalog(wire);
 try {
  const { close } = await connectLiveChat(context, page, wire, '/configuration/agents');
  cleanup.push(close);
  await page.getByRole('navigation', { name: 'Product areas', exact: true }).getByRole('link', { name: 'Chat', exact: true }).click();
  await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
  const composer = page.locator('acorn-composer:visible');
  const picker = composer.getByRole('button', { name: 'Model: Loading models…', exact: true });
  await expect(picker).toBeDisabled();
  await expect(picker).toHaveAttribute('aria-busy', 'true');
  await expect(picker.locator('acorn-loading-indicator')).toBeVisible();
  await expect(picker.locator('svg[data-acorn-dropdown-caret]')).toHaveCount(0);
  await expect(composer.locator('.acorn-composer-status')).toBeHidden();
  const editor = message(page);
  await editor.fill('Summarize the project notes');
  await expect(editor).toHaveAccessibleDescription('Loading models…');
  const send = composer.getByRole('button', { name: 'Send', exact: true });
  await expect(send).toBeDisabled();
  release();
  const ready = composer.getByRole('button', { name: 'Model: Agent default model', exact: true });
  await expect(ready).toBeEnabled();
  await expect(ready.locator('svg[data-acorn-dropdown-caret]')).toBeVisible();
  await expect(ready.locator('acorn-loading-indicator')).toHaveCount(0);
  await expect(editor).toHaveText('Summarize the project notes');
  await expect(send).toBeEnabled();
 } finally {
  release();
 }
});

test('a direct Chat load keeps the startup logo until the saved conversation and model picker are ready', async ({ context, page }) => {
 const wire = sdkChatApi();
 const release = pauseModelCatalog(wire);
 try {
  const { close } = await connectLiveChat(context, page, wire);
  cleanup.push(close);
  await expect(startupStatus(page)).toBeVisible();
  await expect(message(page)).toHaveCount(0);
 } finally {
  release();
 }
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await expect(message(page)).toBeEditable();
 await expect(startupStatus(page)).toHaveCount(0);
});

test('Chat identifies an unavailable agent default and requires an available model to send', async ({ context, page }) => {
 const wire = sdkChatApi();
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'configured-model' } });
 wire.failures.set('GET /api/v1/models', 503);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);

 const retry = page.getByRole('button', { name: 'Retry loading models', exact: true });
 await expect(retry).toBeVisible();
 const composer = page.locator('acorn-composer:visible');
 await expect(composer.getByText('Couldn’t load models.', { exact: true })).toBeVisible();
 await expect(composer.getByText('Model availability could not be verified.', { exact: true }).filter({ visible: true })).toHaveCount(0);
 wire.failures.delete('GET /api/v1/models');
 await retry.click();
 const model = page.getByRole('button', { name: 'Model: configured-model', exact: true });
 await expect(model).toBeVisible();
 await expect(retry).toBeHidden();
 const reason = composer.getByText(/This model is unavailable in this workspace\./).filter({ visible: true });
 await expect(reason).toHaveCount(1);
 await expect(composer.locator('acorn-inline-alert:visible')).toContainText('Choose another model.');

 const editor = message(page);
 const send = page.getByRole('button', { name: 'Send', exact: true });
 await expect(editor).toHaveAccessibleDescription('This model is unavailable in this workspace. Choose another model.');
 await editor.fill('Keep this draft while choosing a model');
 await expect(send).toBeDisabled();
 await editor.press('Enter');
 expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(0);

 await model.click();
 await page.getByRole('button', { name: /^Model / }).click();
 await expect(page.getByRole("option", { name: "Ready model", exact: true })).toBeVisible();
 await expect(page.getByRole('option', { name: 'configured-model', exact: true })).toHaveCount(0);
 await page.getByRole('option', { name: 'Ready model', exact: true }).click();
 await page.keyboard.press('Escape');
 await expect(editor).toHaveText('Keep this draft while choosing a model');
 await expect(send).toBeEnabled();
 await expect(reason).toHaveCount(0);
 await expect(editor).not.toHaveAccessibleDescription(/This model is unavailable/);
 await send.click();
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 expect(wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'))?.body).toMatchObject({ model: 'model-ready' });
});

test('Chat retries a failed model catalog beside the composer with an inherited runtime default', async ({ context, page }) => {
 const wire = sdkChatApi();
 Object.assign(wire.base.core.roots[0]!, { llm_config: {} });
 const catalogRequest = 'GET /api/v1/models';
 wire.failures.set(catalogRequest, 503);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);

 const composer = page.locator('acorn-composer:visible');
 const notice = composer.locator('acorn-inline-alert').filter({ hasText: 'Couldn’t load models.' });
 const retry = notice.getByRole('button', { name: 'Retry loading models', exact: true });
 await expect(retry).toBeVisible();
 await expect(page.getByText('Couldn’t load models.', { exact: true }).filter({ visible: true })).toHaveCount(1);

 const draft = 'Keep this draft while loading models';
 const editor = message(page);
 const send = composer.getByRole('button', { name: 'Send', exact: true });
 await expect(send).toBeDisabled();
 await editor.fill(draft);
 await expect(send).toBeDisabled();

 wire.failures.delete(catalogRequest);
 const release = pauseModelCatalog(wire);
 try {
  await retry.click();
  await expect(notice).toBeHidden();
  const picker = composer.getByRole('button', { name: 'Model: Loading models…', exact: true });
  await expect(picker).toBeDisabled();
  await expect(picker).toHaveAttribute('aria-busy', 'true');
  await expect(picker.locator('acorn-loading-indicator')).toBeVisible();
  await expect(picker.locator('svg[data-acorn-dropdown-caret]')).toHaveCount(0);
  await expect(send).toBeDisabled();
 } finally {
  release();
 }
 const ready = composer.getByRole('button', { name: 'Model: Ready model', exact: true });
 await expect(ready).toBeEnabled();
 await expect(ready.locator('svg[data-acorn-dropdown-caret]')).toBeVisible();
 await expect(ready.locator('acorn-loading-indicator')).toHaveCount(0);
 await expect(editor).toHaveText(draft);
 await expect(send).toBeEnabled();
 await send.click();
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 const submitted = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
 expect(submitted?.body.message).toBe(draft);
 expect(submitted?.body).not.toHaveProperty('model');
});

test('Chat model choices use provider headings and the selected control shows the full name', async ({ context, page }) => {
 const wire = sdkChatApi();
 const direct = 'openai/gpt-5.4-mini', routed = 'openrouter/openai/gpt-5.4-mini';
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model: direct } });
 setCreationModels(wire.base.core.state, [
  { ...modelInfo(direct, { name: 'GPT-5.4 mini' }), provider: 'openai' },
  { ...modelInfo(routed, { name: 'GPT-5.4 mini' }), provider: 'openrouter' },
  { ...modelInfo('openai/gpt-5.4-nano', { name: 'GPT-5.4 nano' }), provider: 'openai' },
 ]);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();

 const picker = page.getByRole('button', { name: /^Model:/ });
 await expect(picker).toHaveAccessibleName('Model: OpenAI - GPT-5.4 Mini');
 await picker.click();
 await page.getByRole('button', { name: /^Model / }).click();
 const mini = page.getByRole('option', { name: /GPT-5.4 Mini$/ });
 await expect(mini).toHaveCount(2);
 await expect(page.getByRole('group', { name: 'OpenAI', exact: true }).getByRole('option', { name: /GPT-5.4 Mini$/ })).toHaveAttribute('aria-selected', 'true');
 await expect(page.getByRole('group', { name: 'OpenRouter', exact: true }).getByRole('option', { name: /GPT-5.4 Mini$/ })).toBeVisible();
 const search = page.getByRole('combobox', { name: 'Search models', exact: true });
 await search.fill('OpenRouter');
 await expect(mini).toHaveCount(1);
 await mini.click();
 await page.keyboard.press('Escape');
 await expect(picker).toHaveAccessibleName('Model: OpenRouter - GPT-5.4 Mini');
 await page.setViewportSize({ width: 390, height: 844 });
 await picker.click();
 await page.getByRole('button', { name: /^Model / }).click();
 await expect(page.getByRole('group', { name: 'OpenRouter', exact: true }).getByRole('option', { selected: true })).toBeInViewport();
 await page.keyboard.press('Escape');
 await page.keyboard.press('Escape');
 await expect(page.getByText('Next message will use OpenRouter - GPT-5.4 Mini.', { exact: true })).toBeVisible();

 await message(page).fill('Summarize the remaining project tasks.');
 await message(page).press('Enter');
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 const send = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
 expect(send?.body).toMatchObject({ model: routed });
});

test('Acorn uses one provider heading for authored and inferred model groups', async ({ context, page }) => {
 const { close } = await connectLiveChat(context, page);
 cleanup.push(close);
 await expect(page.getByRole('button', { name: 'Model: Ready model', exact: true })).toBeVisible();
 await page.evaluate(() => {
  const modelPicker = document.createElement('acorn-model-picker') as ModelPickerElement;
  modelPicker.presentation = 'menu';
  modelPicker.id = 'provider-group-picker-test';
  modelPicker.options = [
   { value: 'automatic', label: 'Automatic', model: null },
   { value: 'gpt-5.4-mini', label: 'GPT-5.4 mini', group: { id: 'direct', label: 'Open AI' } },
   { value: 'openai/gpt-5.4-nano', label: 'GPT-5.4 nano' },
   { value: 'open-router/openai/gpt-5.4-mini', label: 'GPT-5.4 mini' },
  ];
  modelPicker.value = 'gpt-5.4-mini';
  modelPicker.addEventListener('model-picker-change-request', event => {
   modelPicker.value = (event as CustomEvent<{ value: string }>).detail.value;
  });
  document.body.prepend(modelPicker);
 });
 const picker = page.locator('#provider-group-picker-test').getByRole('button', { name: /^Model:/ });
 await expect(picker).toHaveAccessibleName('Model: OpenAI - GPT-5.4 Mini');
 await picker.click();
 await page.getByRole('menuitem', { name: 'Model: OpenAI - GPT-5.4 Mini', exact: true }).click();
 await expect(page.getByText('Open AI', { exact: true })).toHaveCount(1);
 await expect(page.getByRole('menuitemradio', { name: 'GPT-5.4 Mini', exact: true }).first()).toHaveAccessibleDescription('Open AI');
 await expect(page.getByRole('menuitemradio', { name: 'GPT-5.4 Nano', exact: true })).toHaveAccessibleDescription('Open AI');
 await expect(page.getByRole('menuitemradio', { name: 'GPT-5.4 Mini', exact: true }).last()).toHaveAccessibleDescription('OpenRouter');
 await page.getByRole('menuitemradio', { name: 'Automatic', exact: true }).click();
 await expect(picker).toHaveAccessibleName('Model: Automatic');
 await expect(picker.locator('acorn-model-chip')).toBeHidden();
});

test('Chat keeps a duplicate model route readable on a phone', async ({ context, page }) => {
 const wire = sdkChatApi();
 const first = 'openrouter/openai/shared-model', second = 'openrouter/other/shared-model';
 const name = 'Approved Coverage Model for International Customer Support and Policy Classification';
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model: first } });
 setCreationModels(wire.base.core.state, [
  { ...modelInfo(first, { name }), provider: 'openrouter' },
  { ...modelInfo(second, { name }), provider: 'openrouter' },
 ]);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await page.setViewportSize({ width: 390, height: 844 });
 const picker = page.getByRole('button', { name: /^Model:/ });
 await expect(picker).toHaveAccessibleName(`Model: ${first} · ${name}`);
 await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeInViewport();
 await picker.click();
 await page.getByRole('button', { name: /^Model / }).click();
 const selected = page.getByRole('option', { name: `${first} · ${name}`, selected: true });
 await expect(selected).toBeInViewport();
 await expect(page.getByRole('option', { name: `${second} · ${name}`, selected: false })).toBeVisible();
 await expect(selected.locator('[data-acorn-combobox-label]')).toHaveText(`${first} · ${name}`);
});

test('Chat places a model change divider before its next message and restores it on reload', async ({ context, page }) => {
 const wire = sdkChatApi();
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'standard-model' } });
 setCreationModels(wire.base.core.state, [
  modelInfo('standard-model', { name: 'Standard model' }),
  modelInfo('fast-model', { name: 'Fast model' }),
 ]);
 wire.messages.get(savedChatId)!.find(message => message.id === 'saved-answer')!.metadata = { requested_model: 'standard-model' };
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();

 const picker = page.getByRole('button', { name: /^Model:/ });
 const divider = page.getByRole('group', { name: 'Conversation event' })
  .filter({ hasText: 'Model changed from Standard model to Fast model.' });
 async function chooseModel(name: string) {
  await picker.click();
  await page.getByRole('button', { name: /^Model / }).click();
  await page.getByRole('option', { name, exact: true }).click();
  await page.keyboard.press('Escape');
 }
 const preview = page.getByText('Next message will use Fast model.', { exact: true });
 await chooseModel('Fast model');
 await expect(preview).toBeVisible();
 await chooseModel('Standard model');
 await expect(preview).toHaveCount(0);
 await chooseModel('Fast model');
 expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(0);

 const prompt = 'Summarize the remaining project tasks.';
 await message(page).fill(prompt);
 await message(page).press('Enter');
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 await expect(divider).toHaveCount(1);
 const send = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
 expect(send?.body).toMatchObject({
  conversation_id: savedChatId, model: 'fast-model', reasoning: { mode: 'omitted' },
  chat_configuration_changes: [{
   kind: 'model', from_id: 'standard-model', to_id: 'fast-model',
   from_reasoning: { mode: 'omitted' }, to_reasoning: { mode: 'omitted' },
  }],
 });

 wire.answer('The remaining task is to share the notes.');
 await message(page).fill('Which task should I do first?');
 await message(page).press('Enter');
 await expect(page.getByText('The remaining task is to share the notes.', { exact: true })).toBeVisible();
 await expect(divider).toHaveCount(1);
 const followUp = wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat')).at(-1);
 expect(followUp?.body).not.toHaveProperty('chat_configuration_changes');

 await page.reload();
 await expect(divider).toBeVisible();
 await expect(divider).toHaveCount(1);
 const timeline = page.getByRole('list', { name: 'Conversation messages', exact: true });
 const orderedText = await timeline.getByRole('listitem').allTextContents();
 expect(orderedText.findIndex(text => text.includes('Model changed from'))).toBe(orderedText.findIndex(text => text.includes(prompt)) - 1);
 await expect(picker).toHaveAccessibleName('Model: Fast model');
 wire.answer('The notes are ready.');
 await message(page).fill('Are the notes ready?');
 await message(page).press('Enter');
 await expect(page.getByText('The notes are ready.', { exact: true })).toBeVisible();
 const resumed = wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat')).at(-1);
 expect(resumed?.body).toHaveProperty('model', 'fast-model');
 expect(resumed?.body).not.toHaveProperty('chat_configuration_changes');
});

test('new Chat starts with Main and switching applies to the selected conversation', async ({ context, page }) => {
 const wire = sdkChatApi();
 const originalAgent = wire.base.core.roots[0]!;
 wire.base.core.roots.push({ ...originalAgent, ...resourceAuthor });
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 const newChat = page.locator('button[data-action="create"]').and(page.getByRole('button', { name: 'New conversation', exact: true }));
 const agent = page.getByRole('button', { name: /^Agent:/ });
 const createdFor = () => wire.calls.filter(call => call.method === 'POST' && call.path === '/api/v1/conversations').map(call => call.body.agent_id);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await expect(agent).toHaveAccessibleName(`Agent: ${originalAgent.display_name}`);
 await newChat.click();
 await expect(agent).toHaveAccessibleName(`Agent: ${originalAgent.display_name}`);
 await message(page).fill('Help design an agent.');
 await message(page).press('Enter');
 await expect.poll(createdFor).toEqual([originalAgent.id]);
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 await newChat.click();
 await agent.click();
 await page.getByRole('option', { name: resourceAuthor.display_name, exact: true }).click();
 await message(page).fill('Try the customer agent.');
 await message(page).press('Enter');
 await expect.poll(createdFor).toEqual([originalAgent.id, resourceAuthor.id]);
 await expect(page.getByText('Hello from Core', { exact: true }).filter({ visible: true })).toBeVisible();
 await newChat.click();
 await expect(agent).toHaveAccessibleName(`Agent: ${originalAgent.display_name}`);
});

test('Chat selects a workspace specialist by display name and sends to its saved ID', async ({context,page}) => {
 const wire=sdkChatApi();
 const specialist={...wire.base.core.roots[0]!,...resourceAuthor,is_system:false,name:'WeeklyPlanner',display_name:'Weekly Planner Agent'};
 wire.base.core.roots.push(specialist);
 const {close}=await connectLiveChat(context,page,wire);
 cleanup.push(close);
 await page.getByRole('button',{name:'New conversation',exact:true}).click();
 await page.getByRole('button',{name:/^Agent:/}).click();
 await page.getByRole('option',{name:specialist.display_name,exact:true}).click();
 await message(page).fill('Confirm the selected agent.');
 await page.getByRole('button',{name:'Send',exact:true}).click();
 await expect(page.getByText('Hello from Core',{exact:true})).toBeVisible();
 expect(wire.calls.find(c=>c.method==='POST'&&c.path==='/api/v1/conversations')?.body.agent_id).toBe(specialist.id);
 expect(wire.calls.some(c=>c.method==='POST'&&c.path==='/api/v1/agents/'+specialist.id+'/chat')).toBe(true);
});

test('Chat keeps the agent name visible until the composer controls would wrap', async ({ context, page }) => {
 const wire = sdkChatApi();
 const root = wire.base.core.roots[0]!;
 const longName = 'Project Report Author Agent';
 Object.assign(root, { display_name: longName, llm_config: { model: 'reasoning-model' } });
 wire.base.core.roots.push({
  ...root, id: '90000000-0000-4000-8000-000000000009', name: 'ResearchAgent', display_name: 'Research', can_be_chat_root: true,
 } as typeof root);
 setCreationModels(wire.base.core.state, [modelInfo('reasoning-model', { name: 'GPT-5.4 nano' })]);
 await page.setViewportSize({ width: 1440, height: 900 });
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'New conversation', exact: true }).click();

 const pickers = page.getByRole('group', { name: 'Agent and model', exact: true });
 const agent = pickers.getByRole('button', { name: /^Agent:/ });
 const icon = agent.locator('[data-acorn-picker-icon]');
 await expect(icon).toBeVisible();
 const compact = () => agent.evaluate(el => el.hasAttribute('data-chat-agent-picker-compact'));
 const add = page.getByRole('button', { name: 'Add to message', exact: true });
 const model = pickers.getByRole('button', { name: /^Model:/ });
 const send = page.getByRole('button', { name: 'Send', exact: true });
 await expect(pickers).toHaveCSS('column-gap', '4px');
 for (const trigger of [agent, model]) {
  await expect(trigger).toHaveCSS('padding', '0px 8px');
  await expect(trigger).toHaveCSS('min-block-size', '32px');
  await expect(trigger).toHaveCSS('border-width', '0px');
  await expect(trigger).toHaveCSS('box-shadow', 'none');
 }
 const rowCount = () => Promise.all([add, agent, model, send].map(control => control.boundingBox()))
  .then(boxes => new Set(boxes.map(box => box && Math.round(box.y + box.height / 2))).size);

 await expect(agent).toHaveAccessibleName(`Agent: ${longName}`);
 await expect.poll(compact).toBe(false);
 await expect.poll(rowCount).toBe(1);
 await page.setViewportSize({ width: 450, height: 900 });
 await expect.poll(compact).toBe(true);
 await expect(icon).toBeVisible();
 await expect(agent).toHaveAccessibleName(`Agent: ${longName}`);
 await expect(agent).toHaveAccessibleDescription('');
 await expect.poll(rowCount).toBe(1);

 await agent.press('Enter');
 await expect(page.getByRole('option', { name: longName, exact: true })).toHaveAttribute('aria-selected', 'true');
 await page.keyboard.press('Escape');
 await expect(agent).toBeFocused();
 await agent.press('Enter');
 await page.getByRole('option', { name: 'Research', exact: true }).click();
 await expect(agent).toHaveAccessibleName('Agent: Research');
 await expect.poll(compact).toBe(false);
 await expect.poll(rowCount).toBe(1);

 await agent.press('Enter');
 await page.getByRole('option', { name: longName, exact: true }).click();
 await expect.poll(compact).toBe(true);
 await expect(icon).toBeVisible();
 await page.setViewportSize({ width: 1440, height: 900 });
 await expect.poll(compact).toBe(false);
 await expect.poll(rowCount).toBe(1);
});

test('Chat keeps a long model name from wrapping the compact composer toolbar', async ({ context, page }) => {
 const wire = sdkChatApi();
 const root = wire.base.core.roots[0]!;
 const modelName = 'Standard reasoning model for long document and knowledge analysis';
 Object.assign(root, { display_name: 'Artifact Author Agent for Project Reports', llm_config: { model: 'reasoning-model' } });
 wire.base.core.roots.push({
  ...root, id: '90000000-0000-4000-8000-000000000009', name: 'ResearchAgent', display_name: 'Research', can_be_chat_root: true,
 } as typeof root);
 setCreationModels(wire.base.core.state, [modelInfo('reasoning-model', { name: modelName })]);
 await page.setViewportSize({ width: 1440, height: 900 });
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'New conversation', exact: true }).click();
 await page.setViewportSize({ width: 360, height: 900 });

 const composer = page.locator('acorn-composer:visible');
 const add = composer.getByRole('button', { name: 'Add to message', exact: true });
 const agent = composer.getByRole('button', { name: /^Agent:/ });
 const model = composer.getByRole('button', { name: `Model: ${modelName}`, exact: true });
 const send = composer.getByRole('button', { name: 'Send', exact: true });
 await expect(agent.locator('[data-acorn-picker-icon]')).toBeVisible();
 await expect(model).toBeVisible();
 await expect.poll(async () => {
  const boxes = await Promise.all([add, agent, model, send].map(control => control.boundingBox()));
  return new Set(boxes.map(box => box && Math.round(box.y + box.height / 2))).size;
 }).toBe(1);
 await model.press('Enter');
 await expect(composer.getByRole('button', { name: /^Model / })).toBeVisible();
 await page.keyboard.press('Escape');
 await expect(model).toBeFocused();
});

test('switching agents clears reasoning for the old default model', async ({ context, page }) => {
 const wire = sdkChatApi();
 const root = wire.base.core.roots[0]!;
 Object.assign(root, { llm_config: { model: 'standard-model' } });
 const alternate = { ...root, id: '90000000-0000-4000-8000-000000000009', name: 'AlternateAgent', display_name: 'Alternate agent' };
 Object.assign(alternate, { can_be_chat_root: true, llm_config: { model: 'reasoning-model', reasoning: { mode: 'effort', effort: 'low' } } });
 wire.base.core.roots.push(alternate);
 setCreationModels(wire.base.core.state, [
  modelInfo('standard-model', { name: 'Standard model' }),
  Object.assign(modelInfo('reasoning-model', { name: 'Reasoning model' }), { supported_reasoning_efforts: ['low', 'high'] }),
 ]);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'New conversation', exact: true }).click();

 const agent = page.getByRole('button', { name: /^Agent:/ });
 const model = page.getByRole('button', { name: /^Model:/ });
 await agent.click();
 await page.getByRole('option', { name: 'Alternate agent', exact: true }).click();
 await expect(model).toHaveAccessibleName(/Reasoning model.*Low/);
 await model.click();
 await page.getByRole('slider', { name: 'Reasoning effort' }).press('End');
 await expect(model).toHaveText(/High/);
 await expect(page.getByRole('dialog', { name: 'Model and reasoning' }).getByText(/Change declined/)).toBeHidden();
 await page.keyboard.press('Escape');
 await agent.click();
 await page.getByRole('option', { name: 'SDK Coordinator', exact: true }).click();
 await expect(model).toHaveText(/Standard model/);
 await expect(model).not.toHaveText(/High|Low/);

 const editor = message(page);
 await editor.fill('Review the project note');
 await editor.press('Enter');
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 const request = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
 expect(request?.body).toMatchObject({ message: 'Review the project note' });
 expect(request?.body).not.toHaveProperty('reasoning');
 expect(request?.body).not.toHaveProperty('model');
});
test('signed-in Chat loads real SDK history, sends a new conversation and reopens persisted responses',async({page,context})=>{
 const {wire,close}=await connectLiveChat(context,page);cleanup.push(close);await expect(page.getByText('My saved answer',{exact:true})).toBeVisible({timeout:15_000});await expect(page.getByText('Chat is unavailable',{exact:true})).toHaveCount(0);await expect(page.getByText('Fictitious replay',{exact:true})).toHaveCount(0);
 await page.getByRole('button',{name:'New conversation',exact:true}).click();await message(page).fill('Hello from the live Chat entry');await message(page).press('Enter');await expect(page.getByText('Hello from Core',{exact:true})).toBeVisible();expect([...wire.conversations.values()]).toHaveLength(2);
 await page.reload();await expect(page.getByText('My saved answer',{exact:true})).toBeVisible({timeout:15_000});await openSavedConversation(page,'New conversation');await expect(page.getByText('Hello from Core',{exact:true})).toBeVisible();
});

test('focused Chat sends and reopens a conversation without fetching the chat list', async ({ context, page }) => {
 const wire = sdkChatApi();
 const model = 'openai/gpt-5.4-mini';
 Object.assign(wire.base.core.roots[0]!, { llm_config: { model } });
 setCreationModels(wire.base.core.state, [{ ...modelInfo(model, { name: 'GPT-5.4 mini' }), provider: 'openai' }]);
 const { close } = await connectLiveChat(context, page, wire, '/chat/conversations?layout=focused');
 cleanup.push(close);
 const editor = await waitForChatComposer(page);
 const list = page.getByRole('list', { name: 'Conversations', exact: true });
 await expect(list).toHaveCount(0);
 await expect(page.getByText('My saved answer', { exact: true })).toHaveCount(0);
 await expect(editor).toBeEditable();
 await editor.fill('Start a focused conversation');
 await editor.press('Enter');
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 const saved = [...wire.conversations.keys()].find(id => id !== savedChatId)!;
 await expect.poll(() => new URL(page.url()).searchParams.get('conversation')).toBe(saved);
 expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);

 const timeline = page.waitForResponse(response => response.url().includes(`/conversations/${saved}/timeline`));
 await page.route('**/api/v1/agents{,?*}', async route => {
  await timeline;
  await route.fallback();
 });
 await page.reload();
 await expect(page.getByText('Start a focused conversation', { exact: true })).toBeVisible();
 await expect(page.getByRole('button', { name: 'Model: GPT-5.4 Mini', exact: true })).toBeVisible();
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 await expect(list).toHaveCount(0);
 expect(wire.calls.filter(call => call.method === 'GET' && call.path === '/api/v1/conversations')).toEqual([]);
});

test('Chat shares one tenant image across the saved answer and agent picker', async ({ page, context }) => {
 const wire = sdkChatApi();
 const asset = 'c9765a12-040d-43f8-a62f-ca4c868ce087';
 const root = wire.base.core.roots[0]!;
 Object.assign(root, { icon: asset, icon_display: asset });
 const second = { ...root, id: '90000000-0000-4000-8000-000000000009', name: 'Second', display_name: 'Second' };
 Object.assign(second, { icon: 'crew-lead', icon_display: 'crew-lead', can_be_chat_root: true });
 wire.base.core.roots.push(second);
 const fetcher = wire.fetcher;
 let reads = 0;
 wire.fetcher = async (input, init) => {
  if (String(input).endsWith('/icons/' + asset + '/image')) {
   reads++;
   return new Response(Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64'), { headers: { 'Content-Type': 'image/png' } });
  }
  return fetcher(input, init);
 };
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 const image = page.locator('acorn-main-agent-turn:visible [data-acorn-agent-status-header] img');
 await expect(image).toBeVisible();
 await expect.poll(() => image.evaluate(node => (node as HTMLImageElement).naturalWidth)).toBe(1);
 const picker = page.getByRole('button', { name: /^Agent:/ });
 await expect(picker.locator('img')).toHaveAttribute('src', (await image.getAttribute('src'))!);
 await picker.click();
 await expect(page.getByRole('option', { name: 'Second', exact: true }).locator('img')).toHaveAttribute('src', /crew-lead[.]svg$/);
 expect(reads).toBe(1);
});

test('Chat can switch agents in the same conversation and remembers the agent after reload', async ({ page, context }) => {
 const wire = sdkChatApi();
 wire.enableAttachments();
 const root = wire.base.core.roots[0]!;
 Object.assign(root, { icon: 'artificial-intelligence', icon_display: 'artificial-intelligence', icon_color: '#1267AB' });
 const alternate = { ...root, id: '90000000-0000-4000-8000-000000000009', name: 'ResearchAgent', display_name: 'Research agent', can_be_chat_root: true };
 Object.assign(alternate, { icon: 'database', icon_display: 'database' });
 wire.base.core.roots.push(alternate);
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await waitForChatComposer(page);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await page.getByRole('button', { name: 'New conversation', exact: true }).click();
 const picker = page.getByRole('button', { name: /^Agent:/ });
 await expect(picker).toHaveAccessibleName('Agent: SDK Coordinator');
 await expect(picker.locator('use')).toHaveAttribute('href', /#brain$/);
 await expect(picker.locator("[data-acorn-picker-icon] svg")).toHaveCSS("color", "rgb(18, 103, 171)");
 await message(page).fill('Read the project notes');
 await message(page).press('Enter');
 await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
 await expect(picker).toBeVisible();

 await message(page).fill('Check the dates against the schedule');
 await picker.press('Enter');
 const option = page.getByRole('option', { name: 'Research agent', exact: true });
 await expect(option.locator('use[href$="#database"]')).toHaveCount(1);
 await option.click();
 await expect(picker.locator('use')).toHaveAttribute('href', /#database$/);
 await expect(picker).toHaveAccessibleName('Agent: Research agent');
 await expect(message(page)).toHaveText('Check the dates against the schedule');
 expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);
 await page.getByRole('button', { name: 'Add to message', exact: true }).click();
 const fileChooser = await openChatAttachmentFileChooser(page);
 await fileChooser.setFiles({ name: 'schedule.txt', mimeType: 'text/plain', buffer: Buffer.from('The review is on Monday.') });
 const send = page.getByRole('button', { name: 'Send', exact: true });
 await expect(send).toBeEnabled();
 wire.answer('The dates match the schedule.');
 await send.click();
 await expect(page.getByText('The dates match the schedule.', { exact: true })).toBeVisible({ timeout: 15_000 });
 await expect(picker).toHaveAccessibleName('Agent: Research agent');
 await expect(page.getByText('Agent changed from SDK Coordinator to Research agent.', { exact: true })).toBeVisible();

 const sends = wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'));
 expect(sends.map(call => call.path)).toEqual([`/api/v1/agents/${root.id}/chat`, `/api/v1/agents/${alternate.id}/chat`]);
 expect(sends[1]?.body.conversation_id).toBe(sends[0]?.body.conversation_id);
 expect(sends[1]?.body.attachment_ids).toEqual([uploadedChatFileId]);
 expect(wire.calls.find(call => call.method === 'POST' && call.path === '/api/v1/attachments')?.body)
  .toMatchObject({ filename: 'schedule.txt', conversation_id: sends[0]?.body.conversation_id });
 expect(wire.calls.filter(call => call.method === 'POST' && call.path === '/api/v1/conversations')).toHaveLength(1);
 const turnIcons = page.locator('acorn-main-agent-turn:visible [data-acorn-agent-status-header] [data-acorn-timeline-identity] use');
 await expect(turnIcons).toHaveCount(2);
 await expect(turnIcons.first()).toHaveAttribute('href', /#brain$/);
 await expect(turnIcons.last()).toHaveAttribute('href', /#database$/);
 await page.reload();
 await openSavedConversation(page, 'New conversation');
 await expect(picker).toHaveAccessibleName('Agent: Research agent');
 await expect(turnIcons.first()).toHaveAttribute('href', /#brain$/);
 await expect(turnIcons.last()).toHaveAttribute('href', /#database$/);
 await expect(page.getByRole('article', { name: /^SDK Coordinator.*response$/ })).toContainText('Hello from Core');
 await expect(page.getByRole('article', { name: /^Research agent.*response$/ })).toContainText('The dates match the schedule.');
});
test('saved Chat retries a title search and reaches the second page without losing the draft', async ({page,context})=>{
 const wire=sdkChatApi();
 const saved=wire.conversations.get(savedChatId)!;
 for(let index=1;index<=50;index++){
  const id=crypto.randomUUID();
  wire.conversations.set(id,{...saved,id,title:'Budget discussion '+index});
 }
 const older=crypto.randomUUID();
 wire.conversations.set(older,{...saved,id:older,title:'Quarterly budget archive'});
 wire.messages.set(older,[{id:'budget-notes',role:'assistant',content:'The budget notes are in this saved chat.'}]);
 const fetcher=wire.fetcher;
 let pageFailures=2;
 wire.fetcher=async(input,init)=>{
  const url=new URL(input instanceof Request?input.url:input);
  if(url.pathname.endsWith('/api/v1/conversations')&&url.searchParams.has('title_query')&&pageFailures>0){
   pageFailures--;
   return Response.json({detail:'Saved chat search unavailable'},{status:503});
  }
  return fetcher(input,init);
 };
 const {close}=await connectLiveChat(context,page,wire);cleanup.push(close);
 await expect(page.getByText('My saved answer',{exact:true})).toBeVisible({timeout:15_000});
 const search=page.getByRole('searchbox',{name:'Search conversations'});
 const list=page.getByRole('list',{name:'Conversations',exact:true});
 const result=list.getByRole('button',{name:'Quarterly budget archive',exact:true});
 await expect(result).toHaveCount(0);
 await message(page).fill('Keep this draft while I look up the budget');
 await search.fill('  BUDGET  ');
 const searchFailure=page.locator('acorn-conversation-list acorn-empty-state[slot=error]');
 await expect(searchFailure).toBeVisible();
 await expect(searchFailure.getByRole('alert')).toHaveText('Couldn’t search saved chats.');
 await expect(page.getByText('No conversations match your search.',{exact:true})).toBeHidden();
 expect(pageFailures).toBe(0);
 await expect(message(page)).toHaveText('Keep this draft while I look up the budget');
 await searchFailure.getByRole('button',{name:'Retry search',exact:true}).press('Enter');
 await expect(search).toBeFocused();
 await list.getByRole('button',{name:'Budget discussion 50',exact:true}).press('End');
 await expect(result).toBeVisible();
 await expect(list.getByRole('button',{name:'Saved conversation',exact:true})).toHaveCount(0);
 await result.click();
 await expect(page.getByText('The budget notes are in this saved chat.',{exact:true})).toBeVisible();
 await expect(search).toHaveValue('  BUDGET  ');
 await search.fill('No matching title');
 await expect(page.getByText('No conversations match your search.',{exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Clear search',exact:true}).click();
 await openSavedConversation(page,'Saved conversation');
 await expect(message(page)).toHaveText('Keep this draft while I look up the budget');
 const pageRequests=wire.calls.filter(call=>call.path==='/api/v1/conversations'&&call.method==='GET');
 expect(pageRequests.map(call=>new URLSearchParams(call.query).get('title_query'))).toContain('BUDGET');
 expect(pageRequests.every(call=>{
  const query=new URLSearchParams(call.query);
  return query.get('scope')==='visible'&&query.get('origin_type')==='user_chat';
 })).toBe(true);
});
test('explicit Stop keeps waiting for the matching durable run after leaving Chat',async({page,context})=>{
 const wire=sdkChatApi();wire.hold(true);wire.hideRunReceipt();
 const {close}=await connectLiveChat(context,page,wire);cleanup.push(close);
 await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();
 await message(page).fill('Summarize the open decisions from the meeting');
 await message(page).press('Enter');await wire.streamStarted;wire.releaseFirstFrame();
 await expect(message(page)).toBeEmpty();
 await page.getByRole('button',{name:'Stop response',exact:true}).click();
 await expect(page.getByRole('button',{name:'Stopping response…',exact:true})).toBeDisabled();
 await page.getByRole('link',{name:'Agent Configuration',exact:true}).click();
 await expect(page).toHaveURL(/\/configuration\/agents/);
 expect(wire.calls.filter(x=>x.path.includes('/cancel'))).toHaveLength(0);
 wire.revealRunReceipt();
 await expect.poll(()=>wire.calls.filter(x=>x.path.includes('/cancel')).length).toBe(1);
 await expect.poll(()=>[...wire.conversations.values()].some(x=>x.has_active_generation)).toBe(false);
});
test('leaving Chat during generation keeps the saved response running',async({page,context})=>{
 const wire=sdkChatApi();wire.hold(true);
 const {close}=await connectLiveChat(context,page,wire);cleanup.push(close);
 await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();
 await message(page).fill('Draft an agenda for the planning meeting');
 await message(page).press('Enter');await wire.streamStarted;wire.releaseFirstFrame();
 await expect(message(page)).toBeEmpty();
 await page.getByRole('link',{name:'Agent Configuration',exact:true}).click();
 await expect(page).toHaveURL(/\/configuration\/agents/);
 expect(wire.calls.some(call=>call.path.includes('/cancel'))).toBe(false);
 expect(wire.conversations.get(savedChatId)?.has_active_generation).toBe(true);
});
test('a lost send stays blocked when old history has no receipt for that attempted message',async({page,context})=>{
 const wire=sdkChatApi(),{close}=await connectLiveChat(context,page,wire);cleanup.push(close);await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();wire.failures.set('POST /api/v1/agents/90000000-0000-4000-8000-000000000001/chat',503);await message(page).fill('Unconfirmed request');await message(page).press('Enter');await expect(page.getByRole('button',{name:'Check saved response',exact:true})).toBeVisible();await page.getByRole('button',{name:'Check saved response',exact:true}).click();await expect(page.getByRole('button',{name:'Check saved response',exact:true})).toBeEnabled();expect(wire.calls.filter(x=>x.method==='POST'&&x.path.endsWith('/chat'))).toHaveLength(1);
});
test('live Chat retains drafts and fits a narrow keyboard-accessible workspace',async({page,context}, testInfo)=>{
 const {wire,close}=await connectLiveChat(context,page);cleanup.push(close);await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();await message(page).fill('Unsent saved conversation draft');await page.getByRole('button',{name:'New conversation',exact:true}).click();await message(page).fill('Unsent new conversation draft');await openSavedConversation(page,'Saved conversation');await expect(message(page)).toHaveText('Unsent saved conversation draft');
 await expect(page.getByRole('heading',{name:'Chats',exact:true})).toBeVisible();
 await expect(page.getByRole('heading',{name:'Chat',exact:true})).toBeHidden();
 await expect(page.locator('acorn-conversation-list')).toHaveAttribute('appearance','compact');
 await expect(page.getByRole('list',{name:'Conversations',exact:true})).toBeVisible();
 const activeConversation = page.getByRole('button', { name: 'Saved conversation', exact: true });
 const activeRow = page.getByRole('listitem').filter({ has: activeConversation });
 await expect(activeConversation).toHaveAttribute('aria-current', 'true');
 await expect(activeRow).toHaveCSS('border-top-color', 'rgba(0, 0, 0, 0)');
 await expect(page.getByRole('button', {name: /^Agent:/})).toHaveAccessibleName('Agent: SDK Coordinator');
 expect((await message(page).boundingBox())?.width).toBeGreaterThan(450);
 await page.screenshot({path:testInfo.outputPath('live-chat-sdk-desktop.png')});

 await activeConversation.press('Tab');
 await page.keyboard.press('Shift+Tab');
 await expect(activeConversation).toBeFocused();
 await expectFocusFill(activeConversation);

 await page.setViewportSize({width:390,height:844});await expect(page.getByRole('button',{name:'Open navigation',exact:true})).toBeVisible();await expect(message(page)).toBeInViewport();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);await page.screenshot({path:testInfo.outputPath('live-chat-sdk-narrow.png')});expect(wire.calls.filter(x=>x.method==='POST'&&(x.path==='/api/v1/conversations'||x.path.endsWith('/chat')))).toHaveLength(0);
});
test('leaving a clean Chat page mounts Agents without component errors',async({page,context})=>{const {close}=await connectLiveChat(context,page);cleanup.push(close);await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();await page.getByRole('link',{name:'Agent Configuration',exact:true}).click();await expect(page).toHaveURL(/\/configuration\/agents/);await expect(page.getByRole('heading',{name:'Agents',exact:true, level: 1})).toBeVisible();});
test('Keep chatting is the only visible dismissal action and retains the draft', async ({ page, context }) => {
 const { close } = await connectLiveChat(context, page);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 const chatUrl = page.url();
 const draft = message(page);
 const leave = page.getByRole('link', { name: 'Agent Configuration', exact: true });
 const dialog = page.getByRole('alertdialog', { name: 'Leave Chat?' });
 const keep = dialog.getByRole('button', { name: 'Keep chatting', exact: true });
 await draft.fill('Keep my draft');

 await leave.click();
 await expect(dialog.getByRole('button')).toHaveCount(2);
 await page.keyboard.press(await page.evaluate(() => navigator.platform.startsWith('Mac') ? 'Meta+J' : 'Control+J'));
 await expect(dialog).toBeVisible();
 await expect(page.getByRole('heading', { name: 'New conversation', exact: true })).toHaveCount(0);
 await expect(keep).toBeFocused();
 await keep.click();
 await expect(dialog).toBeHidden();
 await expect(leave).toBeFocused();
 await expect(draft).toHaveText('Keep my draft');
 await expect(page).toHaveURL(chatUrl);

 await leave.press('Enter');
 await expect(keep).toBeFocused();
 await page.keyboard.press('Escape');
 await expect(dialog).toBeHidden();
 await expect(leave).toBeFocused();
 await expect(draft).toHaveText('Keep my draft');
 await expect(page).toHaveURL(chatUrl);

 await leave.press('Enter');
 await dialog.getByRole('button', { name: 'Discard drafts and leave', exact: true }).click();
 await expect(page).toHaveURL(/\/configuration\/agents/);
});
test('live report markers become native cards and read-only report bodies with retained close focus', async ({ page, context }, testInfo) => {
 const wire = sdkChatApi();
 const content = [
  '# Focused meetings',
  'Keep the agenda short.',
  '1. Send the agenda\n   - Include the meeting link',
  '## Follow-up',
  '1. Share the notes.\n\n   Include owners and due dates.\n\n2. Update the next agenda.',
  '```text\nOwner: meeting host\n```',
 ].join('\n\n');
 const answer = 'Your report is ready. <artifact-marker type="report" id="report-one" stream_status="completed" />';
 wire.answer(answer);
 wire.events([
  { type: 'delta', call_id: 'root-call', seq: 1, content: answer },
  { type: 'end', call_id: 'root-call', seq: 2, content: { role: 'agent', result: answer } },
 ]);
 wire.hold();
 wire.artifacts.set('report-one', {
  id: 'report-one', conversation_id: savedChatId, artifact_type: 'report',
  content: { title: 'Team check-in guide', content }, state: {},
 });
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 await message(page).fill('Prepare a team guide');
 await page.getByRole('button', { name: 'Send', exact: true }).click();
 const open = page.getByRole('button', { name: 'Open Report', exact: true });
 const stop = page.getByRole('button', { name: 'Stop response', exact: true });
 await expect(stop).toBeVisible();
 await expect(open).toBeVisible();
 await expect(page.getByRole('region', { name: 'Conversation messages', exact: true })).not.toContainText('<artifact-marker');
 await open.click();
 const paragraph = page.getByText('Keep the agenda short.', { exact: true });
 const report = page.locator('acorn-markdown').filter({ has: paragraph });
 await expect(page.getByRole('heading', { name: 'Team check-in guide', exact: true })).toBeVisible();
 await expect(paragraph).toBeVisible();
 wire.advance();
 await expect(stop).toBeHidden();
 await expect(paragraph).toBeVisible();
 await expect(report.getByRole('heading', {name: 'Focused meetings', level: 1})).toHaveCSS('font-size', '28px');
 await expect(report.getByRole('heading', {name: 'Follow-up', level: 2})).toHaveCSS('font-size', '21px');
 const bodyText = report.locator('[data-acorn-prose]').locator('p, ol, ul, li').filter({visible: true});
 for (const text of await bodyText.all()) {
  await expect(text).toHaveCSS('font-size', '14px');
  await expect(text).toHaveCSS('line-height', '22.4px');
 }
 const markers = await report.getByRole('listitem').evaluateAll(items => items.map(item => {
  const marker = getComputedStyle(item, '::marker');
  return [marker.fontSize, marker.lineHeight];
 }));
 expect(markers).toEqual(Array.from({length: 4}, () => ['14px', '22.4px']));
 const code = report.locator('code');
 await expect(code).toHaveCSS('font-family', /monospace/);
 await expect(code).toHaveCSS('font-size', '13px');
 await expect(code).toHaveCSS('line-height', '20.8px');
 await page.screenshot({ path: testInfo.outputPath('live-chat-report-desktop.png') });
 await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
 await expect(open).toBeFocused();
 await page.setViewportSize({ width: 390, height: 844 });
 await open.click();
 await expect(paragraph).toBeInViewport();
 expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
 await page.screenshot({ path: testInfo.outputPath('live-chat-report-narrow.png') });
});

test('a pending cancellation remains guarded until a later acknowledgement and saved inactive state',async({page,context})=>{
 const wire = sdkChatApi();
 wire.hold();
 wire.cancelPending();
 wire.terminalOnCancel();
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();

 const editor = message(page);
 const placeholder = await editor.evaluate(el => getComputedStyle(el, '::before').fontSize);
 await editor.fill('Wait for cancellation');
 const typed = await editor.locator('p').evaluate(el => getComputedStyle(el).fontSize);
 expect(placeholder).toBe(typed);
 const send = page.getByRole('button', { name: 'Send', exact: true });
 await send.click();
 await wire.streamStarted;

 const stop = page.getByRole('button', { name: 'Stop response', exact: true });
 await expect(stop).toBeVisible();
 await expect(send).toBeHidden();
 const composerStatus = page.locator('acorn-composer:visible .acorn-composer-status');
 await expect(composerStatus).toBeHidden();
 const queue = page.getByRole('button', { name: 'Queue message to send after the current response', exact: true });
 await expect(queue).toBeDisabled();
 await editor.fill('Add the shipping deadlines');
 await editor.press('Enter');
 await expect(page.locator('[data-acorn-message-queue]')).toHaveAttribute('title', 'Queued — sending after current response');
 await expect(page.getByText('Add the shipping deadlines', { exact: true })).toBeVisible();
 await expect(editor).toBeEmpty();
 expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);

 await editor.fill('Keep this as a draft');
 await expect(page.getByRole('button', { name: 'Send now', exact: true })).toBeVisible();
 await expect(stop).toBeVisible();
 await expect(stop).toHaveAttribute('title', 'Stop response');
 await stop.focus();
 await stop.press('Space');
 await expect(page.getByRole('button', { name: 'Stopping response…', exact: true })).toBeDisabled();
 await expect(composerStatus).toBeHidden();
 await expect(editor).toBeFocused();
 await expect(page.getByRole('button', { name: 'Stopping response…', exact: true })).toBeHidden();
 await expect(page.getByRole('button', { name: 'Check saved response', exact: true })).toBeHidden();
 await expect(send).toBeVisible();
 await expect(send).toBeEnabled();
 await expect(editor).toHaveText('Keep this as a draft');
 expect(wire.calls.filter(call => call.path.includes('/cancel'))).toHaveLength(2);
 await expect(page.locator('[data-acorn-message-queue]')).toHaveAttribute('title', 'Message saved — use Replay to retry');
 expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);

 await page.reload();
 const queued = page.locator('acorn-user-message-item').filter({ hasText: 'Add the shipping deadlines' });
 await expect(queued.locator('[data-acorn-message-queue]')).toHaveAttribute('title', 'Message saved — use Replay to retry');
 await queued.hover();
 await queued.getByRole('button', { name: 'Replay message' }).click();
 await expect.poll(() => wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat')).map(call => call.body.message)).toEqual([
  'Wait for cancellation', 'Add the shipping deadlines',
 ]);
});

test('Send now and both shortcuts send ahead of older queued messages', async ({ page, context }, testInfo) => {
 const wire = sdkChatApi();
 wire.hold();
 wire.terminalOnCancel();
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 const editor = message(page);
 const sends = () => wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat')).map(call => call.body.message);
 await editor.fill('Summarize the project plan');
 await editor.press('Enter');
 await wire.streamStarted;
 await expect(editor).toBeEmpty();
 await editor.fill('Include the supplier deadlines');
 await page.getByRole('button', { name: 'Queue message to send after the current response', exact: true }).click();
 await expect(page.getByText('Include the supplier deadlines', { exact: true })).toBeVisible();
 const queueBadge = page.getByRole('img', { name: 'Queued — sending after current response' });
 await expect(queueBadge).toBeVisible();
 const offset = await queueBadge.locator('svg').evaluate((icon) => {
  const badge = icon.closest('[data-acorn-message-queue]')!.getBoundingClientRect();
  const glyph = icon.getBoundingClientRect();
  return {
   x: glyph.x + glyph.width / 2 - (badge.x + badge.width / 2),
   y: glyph.y + glyph.height / 2 - (badge.y + badge.height / 2),
  };
 });
 expect(offset).toEqual({ x: 0, y: 0 });
 await editor.fill('Add owners for each milestone');
 await editor.press('Enter');
 await expect(page.getByText('Add owners for each milestone', { exact: true })).toBeVisible();
 await editor.fill('Start with the delivery risks');
 const sendNow = page.getByRole('button', { name: 'Send now', exact: true });
 await expect(sendNow).toBeEnabled();
 await page.screenshot({ path: testInfo.outputPath('chat-queue-actions.png') });
 const queue = page.getByRole('button', { name: 'Queue message to send after the current response', exact: true });
 await expect(queue).toBeEnabled();
 await page.setViewportSize({ width: 390, height: 844 });
 await expect(sendNow).toBeVisible();
 await expect(queue).toBeVisible();
 await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();
 expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
 await page.screenshot({ path: testInfo.outputPath('chat-queue-actions-narrow.png') });
 await editor.press('Control+Enter');
 const priority = ['Summarize the project plan', 'Start with the delivery risks'];
 await expect.poll(sends).toEqual(priority);
 await expect(editor).toBeEmpty();
 await editor.fill('Lead with the pending approvals');
 await editor.press('Meta+Enter');
 priority.push('Lead with the pending approvals');
 await expect.poll(sends).toEqual(priority);
 await expect(editor).toBeEmpty();
 await editor.fill('Focus on the launch blockers');
 await sendNow.click();
 priority.push('Focus on the launch blockers');
 await expect.poll(sends).toEqual(priority);
 await expect(editor).toBeEmpty();
 const busyQueue = page.locator('[data-acorn-message-queue][title="Queued — sending after current response"]');
 await expect(busyQueue).toHaveCount(2);
 for(const [index,prompt] of priority.entries()){
  if(!index)continue;
  const previous = wire.calls.find(call => call.body.message === priority[index-1]);
  const cancelIndex = wire.calls.findIndex(call => call.path===runCancellationPath('run-'+previous?.body.message_id));
  expect(cancelIndex).toBeGreaterThan(-1);
  expect(cancelIndex).toBeLessThan(wire.calls.findIndex(call => call.body.message === prompt));
 }
 const nextQueuedStream = page.waitForResponse(response => response.request().method() === 'POST' &&
  new URL(response.url()).pathname.endsWith('/chat') &&
  response.request().postDataJSON()?.message === 'Include the supplier deadlines');
 for (let index = 0; index < 5; index++) wire.advance();
 expect((await nextQueuedStream).ok()).toBe(true);
 await expect.poll(sends).toEqual([...priority, 'Include the supplier deadlines']);
 for (let index = 0; index < 5; index++) wire.advance();
 await expect.poll(sends).toEqual([...priority, 'Include the supplier deadlines', 'Add owners for each milestone']);
 await expect(page.locator('[data-acorn-message-queue]')).toHaveCount(0);
});

test('a direct send rejected as in flight queues and retries the same message', async ({ page, context }) => {
 const wire = sdkChatApi();
 const originalFetch = wire.fetcher;
 const attemptedIds: string[] = [];
 wire.fetcher = async (input, init) => {
  const url = new URL(input instanceof Request ? input.url : input);
  if (init?.method === 'POST' && url.pathname.endsWith('/chat')) {
   const { message_id } = await new Response(init.body).json();
   attemptedIds.push(message_id);
   if (attemptedIds.length === 1) return Response.json({ detail: { error_code: 'turn_in_flight', message: 'A turn is already in flight.' } }, { status: 409 });
  }
  return originalFetch(input, init);
 };
 const { close } = await connectLiveChat(context, page, wire);
 cleanup.push(close);
 await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
 const editor = message(page);
 await editor.fill('Summarize the updated approval requirements');
 await editor.press('Enter');
 await expect(page.locator('[data-acorn-message-queue]')).toBeVisible();
 await expect(editor).toBeEmpty();
 await expect.poll(() => attemptedIds).toHaveLength(2);
 expect(attemptedIds[1]).toBe(attemptedIds[0]);
 await expect(page.locator('[data-acorn-message-queue]')).toHaveCount(0);
});
test('read-only saved activity can leave without cancelling another active response',async({page,context})=>{
 const wire=sdkChatApi();Object.assign(wire.conversations.get(savedChatId)!,{access_level:'viewer',has_active_generation:true});const {close}=await connectLiveChat(context,page,wire);cleanup.push(close);await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();await expect(page.getByRole('button',{name:'Stop response',exact:true})).toBeHidden();await page.getByRole('link',{name:'Agent Configuration',exact:true}).click();await expect(page).toHaveURL(/\/configuration\/agents/);expect(wire.calls.some(x=>x.path.includes('/cancel'))).toBe(false);
});
