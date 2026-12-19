import {expect,test} from '@playwright/test';
import {sdkChatApi,savedChatId} from '../fixtures/sdk-chat-api';
import {liveChatStreamContract} from '../fixtures/live-chat-stream-contract';
import {connectLiveChat,waitForChatComposer} from './chat-live-fixture';

test('live artifact preview updates retain the same card after completion', async ({ page, context }) => {
  const wire = sdkChatApi();
  const artifactId = 'art_renewal_email';
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  const marker = (state: string) => `<artifact-marker type="draft_email" id="${artifactId}" stream_status="${state}" />`;
  const intro = 'Here is the renewal email.';
  const answer = intro + '\n\n' + marker('executing') + marker('complete');
  const preview = (seq: number, title: string, statusLabel: string) => ({
    ...root, type: 'delta', seq, content: {
      type: 'artifact_result_delta', artifact_id: artifactId, artifact_type: 'draft_email', conversation_id: savedChatId,
      content: { subject: 'Renewal follow-up' }, preview: { title }, state: { status_label: statusLabel },
    },
  });
  const frames = [
    { ...root, type: 'delta', seq: 1, content: intro + '\n\n' + marker('executing') },
    preview(2, 'Renewal email outline', 'Preparing draft'),
    preview(3, 'Renewal follow-up email', 'Draft ready for review'),
    { ...root, type: 'delta', seq: 4, content: marker('complete') },
    { ...root, type: 'end', seq: 5, content: { role: 'agent', result: answer } },
  ];
  wire.events(frames);
  wire.saveTimeline(frames);
  wire.answer(answer);
  wire.hold();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Draft a renewal follow-up email');
    await editor.press('Enter');
    await wire.streamStarted;
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const card = turn.locator('acorn-artifact-result-item');
    await expect(card.getByRole('button', { name: 'Open Draft email', exact: true })).toBeVisible();
    await expect(card.getByRole('status', { name: 'Generating…', exact: true })).toBeVisible();
    const firstCard = await card.elementHandle();

    wire.advance();
    await expect(card.getByRole('button', { name: 'Open Renewal email outline', exact: true })).toBeVisible();
    await expect(card.getByText('Preparing draft', { exact: true })).toBeVisible();
    wire.advance();
    await expect(card.getByRole('button', { name: 'Open Renewal follow-up email', exact: true })).toBeVisible();
    await expect(card.getByText('Draft ready for review', { exact: true })).toBeVisible();
    await expect(card.getByRole('status', { name: 'Draft ready for review', exact: true })).toBeVisible();
    wire.advance();
    await expect(card.getByRole('status')).toHaveCount(0);
    await expect(card.getByText('Draft ready for review', { exact: true })).toBeVisible();
    await expect(card).toHaveCount(1);
    expect(await firstCard?.evaluate(element => element.isConnected)).toBe(true);
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();

    wire.advance();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await page.reload();
    await expect(card.getByRole('button', { name: 'Open Renewal follow-up email', exact: true })).toBeVisible();
    await expect(card.getByText('Draft ready for review', { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('reconnect preserves newer artifact metadata while removing stale previews', async ({ page, context }) => {
  const wire = sdkChatApi();
  const artifactId = 'art_launch_forecast';
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  const intro = 'Here is the launch forecast.';
  const recoveredLine = 'The calendar confirms the pilot date.';
  const marker = (state: string) => `<artifact-marker type="report" id="${artifactId}" stream_status="${state}" />`;
  const prefix = intro + '\n\n' + marker('executing');
  const text = (seq: number, content: string) => ({ ...root, type: 'delta', seq, content });
  const result = (seq: number, title: string, statusLabel: string, id = artifactId) => ({
    ...root, type: 'delta', seq,
    content: { type: 'artifact_result_delta', artifact_id: id, artifact_type: 'report', conversation_id: savedChatId,
      content: { content: title }, preview: { title }, state: { status_label: statusLabel } },
  });
  const initial = text(1, prefix);
  const recoveredText = text(11, '\n\n' + recoveredLine);
  const old = result(6, 'Forecast outline', 'Writing outline');
  const live = result(9, 'Launch forecast', 'Checking the calendar');
  const pilot = result(10, 'Pilot report', 'Checking sources', 'art_pilot_report');
  const final = result(13, 'Confirmed launch forecast', 'Ready for review');
  const answer = prefix + '\n\n' + recoveredLine + marker('complete');
  const settled = [initial, recoveredText, final, text(14, marker('complete')),
    { ...root, type: 'end', seq: 15, content: { role: 'agent', result: answer } }];
  wire.events([initial, live, pilot, { type: 'stream_detached', seq: 12, content: { conversation_id: savedChatId } }]);
  wire.answer(answer);
  wire.saveTimeline(settled);
  wire.hold();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Check the launch forecast against the calendar.');
    await editor.press('Enter');
    await wire.streamStarted;
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const card = turn.locator('acorn-artifact-result-item');
    await expect(card.getByRole('button', { name: 'Open Report', exact: true })).toBeVisible();
    wire.advance();
    await expect(card.getByRole('button', { name: 'Open Launch forecast', exact: true })).toBeVisible();

    wire.advance();
    const pilotCard = card.getByRole('button', { name: 'Open Pilot report', exact: true });
    await expect(pilotCard).toBeVisible();

    const run = wire.runs.get(savedChatId)![0]!;
    const snapshot = (active: boolean, seq: number) => ({
      type: 'conversation_snapshot', conversation_id: savedChatId, seq,
      content: {
        conversation: { ...wire.conversations.get(savedChatId), has_active_generation: active },
        messages: [...wire.messages.get(savedChatId)!, {
          id: 'answer-' + run.message_id, role: 'assistant', content: active ? prefix + '\n\n' + recoveredLine : answer,
          request_user_part_id: run.message_id, metadata: { root_call_id: root.call_id },
          unifiedEvents: active ? [initial, old, recoveredText] : settled,
        }],
        runs: [{ ...run, root_call_id: root.call_id, status: active ? 'running' : 'completed', done: !active }],
        parts: [], markers: [], is_active: active, active_run_ids: active ? [run.id] : [],
        cursor: { max_seq: seq, conversation_replay_version: 1 },
      },
    });
    wire.recovery([snapshot(true, 12), snapshot(false, 15)], true);
    wire.advance();
    await expect(turn.getByText(recoveredLine, { exact: true })).toBeVisible();
    await expect(card.getByRole('button', { name: 'Open Launch forecast', exact: true })).toBeVisible();
    await expect(card.getByText('Checking the calendar', { exact: true })).toBeVisible();
    await expect(pilotCard).toBeVisible();
    await expect(turn.getByText('Forecast outline', { exact: true })).toHaveCount(0);

    wire.finishRecovery();
    await expect(card.getByRole('button', { name: 'Open Confirmed launch forecast', exact: true })).toBeVisible();
    await expect(card.getByText('Ready for review', { exact: true })).toBeVisible();
    await expect(pilotCard).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
  } finally {
    await close();
  }
});

test('the same artifact card displays live preview titles and status labels', async ({ page, context }) => {
  const wire = sdkChatApi();
  const artifactId = 'art_renewal_email';
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  const marker = (state: string) => `<artifact-marker type="draft_email" id="${artifactId}" stream_status="${state}" />`;
  const intro = 'Here is the renewal email.';
  const answer = intro + '\n\n' + marker('executing') + marker('complete');
  const preview = (seq: number, title: string, statusLabel: string) => ({
    ...root, type: 'delta', seq, content: {
      type: 'artifact_result_delta', artifact_id: artifactId, artifact_type: 'draft_email', conversation_id: savedChatId,
      content: { subject: 'Renewal follow-up' }, preview: { title }, state: { status_label: statusLabel },
    },
  });
  const frames = [
    { ...root, type: 'delta', seq: 1, content: intro + '\n\n' + marker('executing') },
    preview(2, 'Renewal email outline', 'Preparing draft'),
    preview(3, 'Renewal follow-up email', 'Draft ready for review'),
    { ...root, type: 'delta', seq: 4, content: marker('complete') },
    { ...root, type: 'end', seq: 5, content: { role: 'agent', result: answer } },
  ];
  wire.events(frames);
  wire.saveTimeline(frames);
  wire.answer(answer);
  wire.hold();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Draft a renewal follow-up email');
    await editor.press('Enter');
    await wire.streamStarted;
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const card = turn.locator('acorn-artifact-result-item');
    await expect(card.getByRole('button', { name: 'Open Draft email', exact: true })).toBeVisible();
    const firstCard = await card.elementHandle();

    wire.advance();
    await expect(card.getByRole('button', { name: 'Open Renewal email outline', exact: true })).toBeVisible();
    await expect(card.getByText('Preparing draft', { exact: true })).toBeVisible();
    wire.advance();
    await expect(card.getByRole('button', { name: 'Open Renewal follow-up email', exact: true })).toBeVisible();
    await expect(card.getByText('Draft ready for review', { exact: true })).toBeVisible();
    await expect(card.getByRole('status', { name: 'Draft ready for review', exact: true })).toBeVisible();
    wire.advance();
    await expect(card.getByRole('status')).toHaveCount(0);
    await expect(card.getByText('Draft ready for review', { exact: true })).toBeVisible();
    await expect(card).toHaveCount(1);
    expect(await firstCard?.evaluate(element => element.isConnected)).toBe(true);
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();

    wire.advance();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await page.reload();
    await expect(card.getByRole('button', { name: 'Open Renewal follow-up email', exact: true })).toBeVisible();
    await expect(card.getByText('Draft ready for review', { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('a reconnect adds recovered prose while retaining newer artifact metadata', async ({ page, context }) => {
  const wire = sdkChatApi();
  const artifactId = 'art_launch_forecast';
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  const intro = 'Here is the launch forecast.';
  const recoveredLine = 'The calendar confirms the pilot date.';
  const marker = (state: string) => `<artifact-marker type="report" id="${artifactId}" stream_status="${state}" />`;
  const prefix = intro + '\n\n' + marker('executing');
  const text = (seq: number, content: string) => ({ ...root, type: 'delta', seq, content });
  const result = (seq: number, title: string, statusLabel: string) => ({
    ...root, type: 'delta', seq,
    content: { type: 'artifact_result_delta', artifact_id: artifactId, artifact_type: 'report', conversation_id: savedChatId,
      content: { content: title }, preview: { title }, state: { status_label: statusLabel } },
  });
  const initial = text(1, prefix);
  const recoveredText = text(10, '\n\n' + recoveredLine);
  const old = result(6, 'Forecast outline', 'Writing outline');
  const live = result(9, 'Launch forecast', 'Checking the calendar');
  const final = result(12, 'Confirmed launch forecast', 'Ready for review');
  const answer = prefix + '\n\n' + recoveredLine + marker('complete');
  const settled = [initial, recoveredText, final, text(13, marker('complete')),
    { ...root, type: 'end', seq: 14, content: { role: 'agent', result: answer } }];
  wire.events([initial, live, { type: 'stream_detached', seq: 11, content: { conversation_id: savedChatId } }]);
  wire.answer(answer);
  wire.saveTimeline(settled);
  wire.hold();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Check the launch forecast against the calendar.');
    await editor.press('Enter');
    await wire.streamStarted;
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const card = turn.locator('acorn-artifact-result-item');
    await expect(card.getByRole('button', { name: 'Open Report', exact: true })).toBeVisible();
    wire.advance();
    await expect(card.getByRole('button', { name: 'Open Launch forecast', exact: true })).toBeVisible();

    const run = wire.runs.get(savedChatId)![0]!;
    const snapshot = (active: boolean, seq: number) => ({
      type: 'conversation_snapshot', conversation_id: savedChatId, seq,
      content: {
        conversation: { ...wire.conversations.get(savedChatId), has_active_generation: active },
        messages: [...wire.messages.get(savedChatId)!, {
          id: 'answer-' + run.message_id, role: 'assistant', content: active ? prefix + '\n\n' + recoveredLine : answer,
          request_user_part_id: run.message_id, metadata: { root_call_id: root.call_id },
          unifiedEvents: active ? [initial, old, recoveredText] : settled,
        }],
        runs: [{ ...run, root_call_id: root.call_id, status: active ? 'running' : 'completed', done: !active }],
        parts: [], markers: [], is_active: active, active_run_ids: active ? [run.id] : [],
        cursor: { max_seq: seq, conversation_replay_version: 1 },
      },
    });
    wire.recovery([snapshot(true, 11), snapshot(false, 14)], true);
    wire.advance();
    await expect(turn.getByText(recoveredLine, { exact: true })).toBeVisible();
    await expect(card.getByRole('button', { name: 'Open Launch forecast', exact: true })).toBeVisible();
    await expect(card.getByText('Checking the calendar', { exact: true })).toBeVisible();
    await expect(turn.getByText('Forecast outline', { exact: true })).toHaveCount(0);

    wire.finishRecovery();
    await expect(card.getByRole('button', { name: 'Open Confirmed launch forecast', exact: true })).toBeVisible();
    await expect(card.getByText('Ready for review', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
  } finally {
    await close();
  }
});

test('snc-spa live deltas use retained Acorn progress and partial-result readers before the final answer',async({page,context},info)=>{
 const errors:string[]=[];page.on('pageerror',e=>errors.push(e.message));page.on('console',m=>{if(m.type()==='warning'&&m.text().startsWith('acorn-'))errors.push(m.text());});
 const wire=sdkChatApi();wire.events([{...liveChatStreamContract[0],type:'delta',content:'<artifact-marker type="report" id="report-live" stream_status="executing" />'},...liveChatStreamContract.slice(1)]);wire.answer('Hello from Core <artifact-marker type="report" id="report-live" stream_status="complete" />');wire.artifacts.set('report-live',{id:'report-live',conversation_id:savedChatId,artifact_type:'report',content:{title:'Notes report',content:'Initial report section.'},state:{stream_status:'executing'}});wire.hold();const {close}=await connectLiveChat(context,page,wire);
 try{
  await expect(page.getByText('My saved answer',{exact:true})).toBeVisible();const editor=page.getByRole('textbox',{name:'Message',exact:true});await editor.fill('Read my notes');await editor.press('Enter');await wire.streamStarted;
  await expect(page.locator('acorn-agent-call')).toHaveCount(0);
  wire.advance();const call=page.locator('acorn-tool-call-reader');await expect(call).toHaveCount(1);await call.locator('summary').filter({hasText:'read_notes'}).click();
  wire.advance();await call.locator('summary').filter({hasText:'Progress'}).click();const progress=call.locator('acorn-tool-progress-reader');await expect(progress.getByRole('heading',{name:'Searching notes',exact:true})).toBeVisible();
  wire.advance();await expect(progress.getByRole('heading',{name:'Summarizing notes',exact:true})).toBeVisible();await expect(progress.getByRole('heading',{name:'Searching notes',exact:true})).toBeHidden();
  wire.advance();await expect(call.getByText('First visible result',{exact:true})).toBeVisible();
  wire.advance();await expect(call.getByText('Latest visible result',{exact:true})).toBeVisible();await expect(call.getByText('First visible result',{exact:true})).toBeHidden();
  const loading = page.getByRole('status', { name: 'Generating…', exact: true });
  await expect(loading.locator('acorn-loading-indicator')).toBeVisible();
  await page.screenshot({path:info.outputPath('live-chat-streaming-partial.png')});
  await page.setViewportSize({width:390,height:844});await expect.poll(()=>page.evaluate(()=>Math.max(0,document.documentElement.scrollWidth-innerWidth))).toBeLessThanOrEqual(1);await page.screenshot({path:info.outputPath('live-chat-streaming-partial-narrow.png')});await page.setViewportSize({width:1440,height:900});
  wire.advance();await page.getByRole('button',{name:'Open Report',exact:true}).click();await expect(page.getByText('Initial report section.',{exact:true})).toBeVisible();
  const exportButton = page.getByRole('button', { name: 'Export', exact: true });
  await expect(exportButton).toBeDisabled();
  await expect(exportButton).toHaveAccessibleDescription('Wait for the report to finish generating.');
  await exportButton.focus();
  await expect(page.getByRole('tooltip', { name: 'Wait for the report to finish generating.' })).toBeVisible();
  wire.advance();await expect(page.getByText('New streamed section.',{exact:true})).toBeVisible();
  wire.advance();await expect(call.getByText('Latest visible result',{exact:true})).toBeHidden();
  wire.artifacts.set('report-live',{id:'report-live',conversation_id:savedChatId,artifact_type:'report',content:{title:'Notes report',content:'Saved final report.'},state:{stream_status:'complete'}});wire.advance();wire.advance();await expect(page.getByText('Hello from Core',{exact:true})).toBeVisible();await expect(page.getByRole('button',{name:'Stop response',exact:true})).toBeHidden();await expect(page.getByText('Saved final report.',{exact:true})).toBeVisible();await expect(page.getByRole('heading',{name:'Notes report',exact:true})).toBeFocused();
  await expect(loading).toBeHidden();
  await expect(exportButton).toBeEnabled();
  await expect(exportButton).toHaveAccessibleDescription('');
  await exportButton.click();
  const exportMenu = page.getByRole('menu', { name: 'Export', exact: true });
  await expect(exportMenu.getByRole('menuitem', { name: 'PDF', exact: true })).toBeEnabled();
  await expect(exportMenu.getByRole('menuitem', { name: 'DOCX', exact: true })).toBeEnabled();
 }finally{await close();expect(errors).toEqual([]);}
});

test('a report fault ends the open generation state and Escape restores composer focus', async ({page, context}, info) => {
  const wire = sdkChatApi();
  const artifactId = 'renewal-report';
  const title = 'Renewal report';
  const marker = (status: string) => `<artifact-marker type="report" id="${artifactId}" title="${title}" stream_status="${status}" />`;
  const failure = 'The renewal report could not be generated.';
  const failedResponse = failure + ' ' + marker('failed');
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  wire.events([
    { ...root, type: 'delta', seq: 1, content: marker('executing') },
    { ...root, type: 'delta', seq: 2, content: failedResponse },
    { ...root, type: 'end', seq: 3, content: { role: 'agent', result: failedResponse } },
  ]);
  wire.answer(failedResponse);
  wire.artifacts.set(artifactId, { id: artifactId, conversation_id: savedChatId, artifact_type: 'report', content: { title }, state: { stream_status: 'executing' } });
  wire.hold();
  await page.setViewportSize({ width: 1440, height: 850 });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const composer = page.getByRole('textbox', { name: 'Message', exact: true });
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await composer.fill('Prepare a report on upcoming renewals');
    await composer.press('Enter');
    await wire.streamStarted;
    const open = page.getByRole('button', { name: 'Open ' + title, exact: true });
    await open.press('Enter');
    const loading = page.getByRole('status', { name: 'Generating report', exact: true });
    await expect(loading).toBeVisible();
    wire.artifacts.get(artifactId)!.state = { stream_status: 'failed' };
    wire.advance();
    wire.advance();
    await expect(page.getByText(failure, { exact: true })).toBeVisible();
    await expect(page.getByRole('alert').filter({ hasText: 'This artifact is unavailable.' })).toBeVisible();
    await expect(loading).toBeHidden();
    await expect(open).toBeDisabled();
    const companion = page.locator('acorn-panel[data-acorn-chat-artifact]');
    await expect(companion.getByRole('button', { name: 'Try again', exact: true })).toBeHidden();
    await page.screenshot({ path: info.outputPath('terminal-report-state.png') });
    await page.getByRole('button', { name: 'Close artifact', exact: true }).press('Escape');
    await expect(composer).toBeFocused();
  } finally {
    await close();
  }
});

test('live streaming preserves a paused reading point and drafts while another conversation is active',async({page,context})=>{
 const errors:string[]=[];page.on('pageerror',e=>errors.push(e.message));page.on('console',m=>{if(m.type()==='warning'&&m.text().startsWith('acorn-'))errors.push(m.text());});
 const wire=sdkChatApi();wire.messages.get(savedChatId)!.push(...Array.from({length:36},(_,index)=>({id:'reading-'+index,role:index%2?'assistant':'user',content:`Saved note ${index}. `+'A retained history paragraph. '.repeat(30)})));wire.events(liveChatStreamContract);wire.hold();
 const history = page.waitForResponse(response => response.ok() &&
  new URL(response.url()).pathname.endsWith('/conversations/' + savedChatId + '/timeline'));
 const {close}=await connectLiveChat(context,page,wire);
 try{
  await history;
  const editor=page.getByRole('textbox',{name:'Message',exact:true});
  const viewport = page.getByRole('region', { name: 'Conversation messages', exact: true });
  await expect(page.getByText(/^Saved note \d+\./).first()).toBeVisible({timeout:30_000});
  await editor.fill('Read my notes');await editor.press('Enter');await wire.streamStarted;await editor.fill('Retain the next draft');
  await viewport.evaluate(node => node.scrollTo({ top: 160, behavior: 'instant' }));
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect.poll(() => viewport.evaluate(node => node.scrollTop)).toBe(160);
  await page.getByRole('button',{name:'New conversation',exact:true}).click();await editor.fill('A separate draft');
  for(let index=1;index<liveChatStreamContract.length;index++)wire.advance();await expect.poll(()=>wire.conversations.get(savedChatId)?.has_active_generation).toBe(false);await expect(editor).toHaveText('A separate draft');
  await page.getByRole('list',{name:'Conversations',exact:true}).getByRole('button',{name:'Saved conversation',exact:true}).click();await expect(editor).toHaveText('Retain the next draft');await expect(page.getByText('Hello from Core',{exact:true})).toBeVisible();
  await expect.poll(() => viewport.evaluate(node => node.scrollTop)).toBe(160);

  await viewport.press('Home');
  await expect(viewport).toBeFocused();
  await expect(viewport).toHaveCSS('outline-style', 'none');
  await expect.poll(() => viewport.evaluate(node => node.scrollTop)).toBe(0);
 }finally{await close();expect(errors).toEqual([]);}
});
