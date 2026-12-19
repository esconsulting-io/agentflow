import type { Page } from '@playwright/test';
import { installMentionEditor } from './mentions-mn03-fixture';
export async function installMentionSaves(page: Page) {
  const api = await installMentionEditor(page);
  Object.assign(api.data.host, { canUpdate: true, operationsUrl: '/demo/mentions-operations' });
  const writes: { id: string; key: string; context: string; operationId: string; input: Record<string, unknown> }[] = [];
  const state = { outcome: 'accepted' as 'accepted'|'unknown-applied'|'unknown-unapplied'|'partial-rejected'|'partial-unknown',
    rejection: 0, readFailure: false, readWrongId: false, readCount: 0,
    beforeWrite: async () => {}, beforeRead: async () => {},
    normalize: (raw: Record<string, unknown>) => raw,
    response: (raw: Record<string, unknown>) => raw,
  };
  await page.route('**/*mentions-preview*.json*', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('view') !== 'detail') { await route.fallback(); return; }
    const id = url.searchParams.get('id')!;
    api.calls.push({view:'detail',context:url.searchParams.get('context'),enabledOnly:null,method:'GET',id,includeSourceConfig:url.searchParams.get('include_source_config')});
    state.readCount++;
    const raw=structuredClone(api.details[id]);
    await state.beforeRead();
    if(state.readFailure) { await route.fulfill({status:503,body:'Saved state read unavailable'}); return; }
    if(state.readWrongId) raw!.id='wrong-definition';
    if(raw?.is_system && url.searchParams.get('include_source_config')!=='true') delete raw.source_config;
    await route.fulfill({json:{detail:raw}});
  });
  await page.route('**/demo/mentions-operations?*', async route => {
    const body=route.request().postDataJSON();
    writes.push(structuredClone(body)); await state.beforeWrite();
    if(state.rejection) { await route.fulfill({status:state.rejection,json:{outcome:'rejected',message:`Definition rejected (${state.rejection}).`}}); return; }
    if(state.outcome!=='unknown-unapplied') {
      api.details[body.id] = structuredClone(state.normalize({...api.details[body.id],...structuredClone(body.input)}));
      const summary=api.data.mention_types.find(row=>row.id===body.id);if(summary)Object.assign(summary,structuredClone(api.details[body.id]));
    }
    if(state.outcome.startsWith('unknown-')) { await route.abort('failed'); return; }
    const record=state.response(structuredClone(api.details[body.id]!));
    await route.fulfill({json:{outcome:state.outcome.startsWith('partial-')?'partial':'accepted',record,
      ...(state.outcome.startsWith('partial-')?{availability:state.outcome==='partial-unknown'?'unconfirmed':'rejected',message:'Metadata accepted; the secondary availability result is unresolved.'}:{})}});
  });
  return {...api,state,writes};
}
