import assert from 'node:assert/strict';
import test from 'node:test';
import { workspaceSession } from '../src/lib/core-session.ts';
import { iconFileError, isTenantIcon, sdkTenantIcons } from '../src/lib/tenant-icons.ts';
import { agentIconOptions } from '../src/lib/agent-icons.ts';
import { resolveRecordIcon } from '../src/lib/record-icons.ts';

const id = 'a0000000-0000-4000-8000-000000000001';
const signal = new AbortController().signal;
const library = { icons: [{ id, name: 'Map' }], max_upload_bytes: 1048576, max_icons: 100, can_manage: true };
const image = () => new Response(new Uint8Array([137, 80, 78, 71]), { headers: { 'Content-Type': 'image/png' } });
const file = new File(['<svg/>'], 'map.svg', { type: 'image/svg+xml' });
function setup(fetcher: typeof fetch) {
  const auth = { value: 'Bearer example' };
  const client = workspaceSession('https://example.invalid', { headers: async () => ({ Authorization: auth.value }), async refresh() {} },
    { 'X-AgentFlow-Tenant': 'north', 'X-AgentFlow-Scope-Id': 'child' });
  return { service: sdkTenantIcons(client, fetcher), auth };
}

test('tenant icon uploads use multipart and keep only the active tenant, then rename and delete by ID', async () => {
  const seen: string[] = [];
  const { service } = setup(async (input, init) => {
    const request = new Request(input, init);
    const path = new URL(request.url).pathname;
    seen.push(request.method + ' ' + path);
    assert.equal(request.headers.get('authorization'), 'Bearer example');
    assert.equal(request.headers.get('x-agentflow-tenant'), 'north');
    assert.equal(request.headers.get('x-agentflow-scope-id'), null);
    if (request.method === 'GET') return Response.json(library);
    if (request.method === 'POST') {
      const form = await request.formData();
      assert.equal(form.get('name'), 'Map');
      assert.equal((form.get('file') as File).name, 'map.svg');
      return Response.json(library.icons[0]);
    }
    if (request.method === 'PATCH') {
      assert.deepEqual(await request.json(), { name: 'Region' });
      return Response.json({ id, name: 'Region' });
    }
    return new Response(null, { status: 204 });
  });
  await service.list(signal);
  assert.equal((await service.upload(' Map ', file, signal)).id, id);
  assert.equal((await service.rename(id, 'Region', signal)).name, 'Region');
  await service.remove(id, signal);
  assert.deepEqual(seen, ['GET /api/v1/icons', 'POST /api/v1/icons', 'PATCH /api/v1/icons/' + id, 'DELETE /api/v1/icons/' + id]);
});

test('library limits, malformed IDs and non-managers prevent requests to write or read arbitrary paths', async () => {
  for (const invalid of [id + '\n', id.toUpperCase(), '../icons', 'not-an-id']) assert.equal(isTenantIcon(invalid), false);
  assert.equal(iconFileError(file, file.size), '');
  assert.match(iconFileError(file, file.size - 1), /no larger/);
  assert.match(iconFileError(new File(['x'], 'x.gif', { type: 'image/gif' }), 42), /PNG or SVG/);
  const { service } = setup(async (_, init) => {
    assert.equal(init?.method, 'GET');
    return Response.json({ ...library, can_manage: false });
  });
  await service.list(signal);
  await assert.rejects(service.image('../x'), /Invalid/);
  await assert.rejects(service.upload('Map', file, signal), /cannot manage/);
  await assert.rejects(service.rename(id, 'New', signal), /cannot manage/);
  await assert.rejects(service.remove(id, signal), /cannot manage/);
});

test('a stale library and image are rejected across account changes, and image failures do not poison retries', async () => {
  const pending = Promise.withResolvers<Response>(), sent = Promise.withResolvers<void>();
  let reads = 0;
  const { service, auth } = setup(async input => {
    if (String(input).endsWith('/icons')) { sent.resolve(); return pending.promise; }
    reads++;
    if (reads === 1) return new Response('failed', { status: 404 });
    if (reads === 3) auth.value = 'Bearer changed-again';
    return image();
  });
  const first = service.list(signal);
  await sent.promise;
  auth.value = 'Bearer changed';
  pending.resolve(Response.json(library));
  await assert.rejects(first, /account changed/);
  await assert.rejects(service.image(id));
  const [left, right] = await Promise.all([service.image(id), service.image(id)]);
  assert.equal(left.type, 'image/png');
  assert.equal(left, right);
  assert.equal(reads, 2);
  auth.value = 'Bearer other';
  await assert.rejects(service.image(id), /account changed/);
  assert.equal((await service.image(id)).size, 4);
});

test('every selectable built-in is a unique Core IconSelection key (framework/ui_icon_contract.py at 169f7390a)', () => {
  const accepted = new Set(`
    agentic-playbook crew-lead crew-think crew-know crew-act crew-protect crew-measure crew-under-the-hood
    artificial-intelligence article aws_s3 bar_chart beaker bell_alert bolt book building_office business_center
    calculator calendar calendar_days calendar_month calendar_today chat chat_bubble_left_right chats
    check_circle checklist circle_stack clipboard_document_check clock cloud code_bracket command_line cpu_chip
    currency_dollar dashboard database description document_magnifying_glass document_text email error
    event_available eye film flag folder globe_alt gmail google_calendar google_drive group image insights
    keyword-tag kpi linear link list_bullet lock magnifying_glass map map_pin mark_email_unread newspaper paid
    pause pencil_square perplexity person phone pie_chart play plug-2 plus plus_circle presentation_chart_bar
    progress-circle-3-of-4 python_brand queue_list save search sec_seal show_chart slack slack-agent
    snowflake_brand sparkles table table_cells timeline trash ui-card user user_circle user_plus view_column
    waveform-lines warning web-crawl wrench_screwdriver x_circle youtube
  `.trim().split(/\s+/));
  const choices = agentIconOptions.map(item => item.value);
  assert.deepEqual(choices.filter(key => !accepted.has(key)), []);
  assert.equal(new Set(choices).size, choices.length);
});

test('library responses can omit default limits without making the icons unavailable', async () => {
  const { service } = setup(async () => Response.json({ icons: library.icons, can_manage: false }));
  assert.deepEqual(await service.list(signal), { ...library, can_manage: false });
});

test('a denied refresh invalidates previous write access until the library loads again', async () => {
  let reads = 0;
  const { service } = setup(async (_input, init) => {
    assert.equal(init?.method, 'GET');
    return ++reads === 1 ? Response.json(library) : Response.json({ detail: 'Forbidden' }, { status: 403 });
  });
  await service.list(signal);
  await assert.rejects(service.list(signal));
  await assert.rejects(service.rename(id, 'Renamed', signal), /Reopen the icon picker/);
  assert.equal(reads, 2);
});

test('a late library read cannot restore revoked management permission', async () => {
  const first = Promise.withResolvers<Response>();
  const started = Promise.withResolvers<void>();
  let read = 0;
  const { service } = setup(async (_input, init) => {
    assert.equal(init?.method, 'GET');
    if (++read === 1) { started.resolve(); return first.promise; }
    return Response.json({ ...library, can_manage: false });
  });
  const earlier = service.list(signal);
  await started.promise;
  await service.list(signal);
  first.resolve(Response.json(library));
  assert.equal((await earlier).can_manage, false);
  await assert.rejects(service.remove(id, signal), /cannot manage/);
});

test('every built-in option has artwork, and saved Crew artwork resolves without a network API', () => {
  for (const { value } of agentIconOptions) {
    const graphic = resolveRecordIcon({ icon: value });
    if (value !== 'agent' && graphic.kind === 'outline') assert.notEqual(graphic.name, 'robot', value);
  }
  assert.deepEqual(resolveRecordIcon({ icon: 'crew-know' }), { kind: 'image', url: '/agent-icons/crew-know.svg' });
});
