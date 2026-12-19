import {test} from 'node:test';
import assert from 'node:assert/strict';
import {artifactAuthoringText,liveChatPresentation,projectChatTurnContent} from '../src/lib/chat-artifact-presentation.ts';

const marker = '<artifact-marker type="draft_artifact_renderer" id="draft-1" stream_status="complete" />';
test('live report markers project into one card while fenced and escaped examples stay literal',()=>{
 const tag='<artifact-marker type="report" id="report-1" stream_status="in_progress" />',ready='<artifact-marker id="report-1" type="report" stream_status="completed" />';
 const value=liveChatPresentation('Your report. '+tag+ready);assert.equal(value.text,'Your report. ');assert.deepEqual(value.artifacts,[{id:'report-1',type:'report',title:'Report',state:'ready'}]);
 const example='Example: `'+tag+'`';assert.equal(liveChatPresentation(example).text,example);assert.equal(liveChatPresentation('\\'+tag).text,'\\'+tag);assert.equal(liveChatPresentation('Ready <artifact-mar',true).text,'Ready ');
});

test('artifact markers keep their first position across reply segments and adopt the last state', () => {
  const report = (id: string, state = 'complete') => `<artifact-marker type="report" id="${id}" stream_status="${state}" />`;
  const first = 'Here is the forecast.' + report('forecast', 'in_progress') + 'I checked the source.';
  const last = 'Here is the summary.' + report('summary') + report('forecast') + 'Both are ready.';
  const call = { kind: 'call', callId: 'source-check' } as const;
  const result = projectChatTurnContent([
    { kind: 'text', text: first }, call, { kind: 'text', text: last },
  ], liveChatPresentation(first + last), false);
  assert.deepEqual(result.timeline, [
    { kind: 'text', text: 'Here is the forecast.' },
    { kind: 'artifact', id: 'forecast' },
    { kind: 'text', text: 'I checked the source.' },
    call,
    { kind: 'text', text: 'Here is the summary.' },
    { kind: 'artifact', id: 'summary' },
    { kind: 'text', text: 'Both are ready.' },
  ]);
  assert.deepEqual(result.artifacts.map(({ id, state }) => [id, state]), [['forecast', 'ready'], ['summary', 'ready']]);
});

test('saved markers retain their text position even at a tool boundary', () => {
  const report = '<artifact-marker type="report" id="forecast" stream_status="complete" />';
  const timeline = [
    { kind: 'text', text: 'Forecast: Ready.' },
    { kind: 'call', callId: 'source-check' },
    { kind: 'text', text: ' Verified.' },
  ] as const;
  assert.deepEqual(projectChatTurnContent(timeline, liveChatPresentation('Forecast:' + report + ' Ready. Verified.'), false).timeline, [
    { kind: 'text', text: 'Forecast:' },
    { kind: 'artifact', id: 'forecast' },
    { kind: 'text', text: ' Ready.' },
    timeline[1],
    timeline[2],
  ]);
  assert.deepEqual(projectChatTurnContent(timeline, liveChatPresentation('Forecast: Ready.' + report + ' Verified.'), false).timeline, [
    timeline[0], { kind: 'artifact', id: 'forecast' }, timeline[1], timeline[2],
  ]);
  assert.deepEqual(projectChatTurnContent(timeline, liveChatPresentation('Forecast:' + report + ' Updated.'), false).timeline, timeline);
});

test('an activity boundary preserves fenced examples and a split marker stays where it began', () => {
  const report = '<artifact-marker type="report" id="forecast" />';
  const call = { kind: 'call', callId: 'source-check' } as const;
  const opening = '```xml\n';
  const example = report + '\n```';
  const fenced = [{ kind: 'text', text: opening }, call, { kind: 'text', text: example }] as const;
  assert.deepEqual(projectChatTurnContent(fenced, liveChatPresentation(opening + example), false), {
    timeline: [fenced[0], call, { kind: 'text', text: '&lt;' + example.slice(1) }], artifacts: [],
  });
  const quoted = '> ~~~xml\n> ' + report + '\n> ~~~';
  assert.equal(liveChatPresentation(quoted).text, quoted);
  assert.deepEqual(liveChatPresentation(quoted).artifacts, []);

  const before = 'The forecast is ready.';
  const after = 'I’ll verify the source.';
  const split = [{ kind: 'text', text: before + report.slice(0, 19) }, call, { kind: 'text', text: report.slice(19) + after }] as const;
  assert.deepEqual(projectChatTurnContent(split, liveChatPresentation(before + report + after), false).timeline, [
    { kind: 'text', text: before }, { kind: 'artifact', id: 'forecast' }, call, { kind: 'text', text: after },
  ]);
});

test('settled prose after the last saved delta extends the same timeline row', () => {
  const timeline = [{ kind: 'text', text: 'Here is the ' }] as const;
  const response = liveChatPresentation('Here is the forecast.');
  assert.deepEqual(projectChatTurnContent(timeline, response, false).timeline, [
    { kind: 'text', text: 'Here is the forecast.' },
  ]);
});

test('a saved body can restore an earlier marker while newer event markers retain their state', () => {
  const pending = '<artifact-marker type="report" id="forecast" title="Forecast" stream_status="in_progress" />';
  const ready = '<artifact-marker type="report" id="forecast" stream_status="complete" />';
  const updated = projectChatTurnContent([
    { kind: 'text', text: 'Forecast: Ready.' + ready },
  ], liveChatPresentation('Forecast:' + pending + ' Ready.', true), true);
  assert.deepEqual(updated.timeline, [
    { kind: 'text', text: 'Forecast:' }, { kind: 'artifact', id: 'forecast' }, { kind: 'text', text: ' Ready.' },
  ]);
  assert.deepEqual(updated.artifacts, [{ id: 'forecast', type: 'report', title: 'Forecast', state: 'ready' }]);
});

test('draft markers disappear while surrounding Markdown and multiple draft references keep their text', () => {
  const second = "<artifact-marker id='draft-2' title='Review > save' type='draft_artifact_renderer' />";
  assert.equal(artifactAuthoringText(`The **draft** is ready.\n${marker}\n\nReview it before saving. ${second}`), 'The **draft** is ready.\n\n\nReview it before saving. ');
  assert.equal(artifactAuthoringText(marker), '');
});

test('every streamed prefix of a draft marker stays out of assistant prose', () => {
  const value = '<artifact-marker title="Review > save" type="draft_artifact_renderer" id="draft-1" />';
  for (let end = 1; end <= value.length; end++) {
    assert.equal(artifactAuthoringText('Preparing the draft. '+value.slice(0, end), true), 'Preparing the draft. ', `prefix ${end}`);
  }
  assert.equal(artifactAuthoringText('Preparing the draft. <artifact-marker', false), 'Preparing the draft. <artifact-marker');
});

test('literal inline and fenced code examples retain their markers', () => {
  for (const code of [`\`${marker}\``, `\`\`${marker}\`\``, `\`\`\`xml\n${marker}\n\`\`\``, `~~~xml\n${marker}\n~~~`]) {
    assert.equal(artifactAuthoringText(`${code}\n${marker}`), `${code}\n`);
  }
  const unfinishedCode = `\`\`\`xml\n${marker}`;
  assert.equal(artifactAuthoringText(unfinishedCode, true), unfinishedCode);
  assert.equal(artifactAuthoringText('Escaped ticks: \\` '+marker+' \\`'), 'Escaped ticks: \\`  \\`');
});

test('other artifact types, malformed markers and escaped examples remain readable', () => {
  assert.equal(artifactAuthoringText(`Literal: \\${marker}`), `Literal: \\${marker}`);
  assert.equal(artifactAuthoringText('Literal: \\<artifact', true), 'Literal: \\<artifact');
  assert.equal(artifactAuthoringText(`Real marker after an escaped slash: \\\\${marker}`), 'Real marker after an escaped slash: \\\\');
  for (const value of [marker.replace('draft_artifact_renderer', 'draft_email'), marker.replace(' id="draft-1"', ''), marker.replace('/>', '>'), marker.replace('type=', 'data-type='), marker.replace('id=', 'data-id='), `&lt;artifact-marker type="draft_artifact_renderer" id="draft-1" /&gt;`, 'The value is < 3.']) {
    assert.equal(artifactAuthoringText(value), value);
  }
});
