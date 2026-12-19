import { MentionCreateRejected, MentionDeleteRejected, MentionAvailabilityRejected, MentionSaveRejected, parseMentionsHost, parseMentionTypes, parseMentionProviders, parseMentionDetail, parseMentionSearchOptions } from './mentions-repository.ts';
import { canTestMentionSearch } from './mentions-search.ts';
import { readResponseError } from './read-recovery.ts';
import type { MentionsHost, MentionsRepository } from './mentions-repository';
const previewStores = new Map<string, Map<string, Record<string, unknown>>>();
const previewDeletions = new Map<string, Set<string>>();
const previewCreations = new Map<string, Map<string,string>>();

export function createDemoMentionsRepository(contextKey: string, fetcher: typeof fetch = fetch): MentionsRepository {
  let access: MentionsHost | null = null;
  const local = previewStores.get(contextKey) ?? new Map<string, Record<string, unknown>>();
  previewStores.set(contextKey, local);
  const deleted = previewDeletions.get(contextKey) ?? new Set<string>();
  previewDeletions.set(contextKey, deleted);
  const creationReceipts=previewCreations.get(contextKey)??new Map<string,string>();
  previewCreations.set(contextKey,creationReceipts);
  async function read(view: 'host' | 'mention_types' | 'providers' | 'detail' | 'search', signal: AbortSignal, id?: string, includeSourceConfig?: boolean, query?: string) {
    const url = new URL('./mentions-preview.json?no-inline', import.meta.url);
    url.searchParams.set('view', view);
    url.searchParams.set('context', contextKey);
    if (view === 'mention_types') url.searchParams.set('enabled_only', 'false');
    if (view === 'detail') { url.searchParams.set('id', id!); url.searchParams.set('include_source_config', String(includeSourceConfig)); }
    if (view === 'search') { url.searchParams.set('id', id!); url.searchParams.set('query', query!); url.searchParams.set('limit', '5'); }
    const response = await fetcher(url, { signal, cache: 'no-store' });
    if (!response.ok) throw readResponseError('Could not load mention types.', response);
    const value: unknown = await response.json();
    signal.throwIfAborted();
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('The mention catalog response is invalid.');
    const data = value as Record<string, unknown>;
    if (view === 'search') return data;
    if (view === 'detail' && data.detail === undefined) {
      if (deleted.has(id!)) throw new Error('The saved mention is no longer available.');
      const details = data.details;
      if (!details || typeof details !== 'object' || Array.isArray(details)) throw new Error('Missing saved mention details.');
      return structuredClone(local.get(id!) ?? (details as Record<string, unknown>)[id!]);
    }
    return data[view];
  }
  return { mode: 'preview', contextKey,
    async host(signal) { access = parseMentionsHost(await read('host', signal)); return access; },
    async list(_options, signal) {
      const seed=parseMentionTypes(await read('mention_types',signal)),ids=new Set(seed.map(row=>row.id));
      return [...seed.filter(row=>!deleted.has(row.id)).map(row=>local.has(row.id)?parseMentionDetail(local.get(row.id),row.id):row),
        ...[...local].filter(([id])=>!ids.has(id)&&!deleted.has(id)).map(([id,raw])=>parseMentionDetail(raw,id))];
    },
    async providers(signal) { return parseMentionProviders(await read('providers', signal)); },
    async retrieve(id, options, signal) { return parseMentionDetail(await read('detail', signal, id, options.includeSourceConfig), id); },
    async create(identity,input,signal) {
      if(access?.state!=='ready'||access.canManageTenant!==true||access.canCreate!==true)throw new MentionCreateRejected('Mention type creation is unavailable in this workspace.');
      if(input.provider_key!=='static'||!/^[a-z][a-z0-9_]*$/.test(input.key))throw new MentionCreateRejected('Enter a valid manual identifier.');
      if(!access.operationsUrl){
        const previous=creationReceipts.get(identity.operationId);if(previous)return{id:previous};
        const rows=await this.list({enabledOnly:false},signal);
        if(rows.some(row=>row.key===input.key))throw new MentionCreateRejected('Identifier already exists.');
        const id=crypto.randomUUID(),raw={...structuredClone(input),id,is_system:false,locked:false};
        parseMentionDetail(raw,id);local.set(id,raw);creationReceipts.set(identity.operationId,id);return{id};
      }
      const response=await fetcher(access.operationsUrl+'?'+new URLSearchParams({context:contextKey}),{
        method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({...identity,context:contextKey,kind:'create',input}),signal});
      const value=await response.json();signal.throwIfAborted();
      if(value?.outcome==='rejected')throw new MentionCreateRejected(typeof value.message==='string'?value.message:'The creation was rejected.');
      if(!response.ok||value?.outcome!=='accepted'||typeof value.id!=='string'||!value.id.trim())throw new Error('The create outcome is unconfirmed.');
      return{id:value.id};
    },
    async creationOutcome(identity,signal){
      if(!access?.operationsUrl){const id=creationReceipts.get(identity.operationId);return id?{status:'created',id}:{status:'unconfirmed'};}
      const url=access.operationsUrl+'?'+new URLSearchParams({context:contextKey,kind:'create-check',operationId:identity.operationId,key:identity.key});
      const response=await fetcher(url,{signal,cache:'no-store'}),value=await response.json();signal.throwIfAborted();
      if(!response.ok)throw new Error('Could not check the original creation.');
      if(value?.status==='created'&&typeof value.id==='string'&&value.id.trim())return{status:'created',id:value.id};
      if(value?.status==='unconfirmed')return{status:'unconfirmed'};
      throw new Error('Invalid creation receipt.');
    },
    async delete(identity, signal) {
      if (access?.canManageTenant !== true || access.canDelete !== true) throw new MentionDeleteRejected('Deleting is unavailable in this workspace.');
      if (!access.operationsUrl) {
        const saved = parseMentionDetail(await read('detail', signal, identity.id, false), identity.id);
        if (saved.key !== identity.key || saved.locked) throw new MentionDeleteRejected('This mention cannot be deleted.');
        deleted.add(identity.id);local.delete(identity.id);return;
      }
      const response = await fetcher(access.operationsUrl + '?' + new URLSearchParams({context:contextKey}), {
        method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({...identity,context:contextKey,kind:'delete'}),signal,
      });
      signal.throwIfAborted();
      if (response.ok && response.status === 204) return;
      const value = await response.json();
      if (value?.outcome === 'rejected') throw new MentionDeleteRejected(typeof value.message === 'string' ? value.message : 'The deletion was rejected.');
      if (!response.ok || value?.outcome !== 'accepted') throw new Error('The deletion outcome is unconfirmed.');
    },
    async setEnabled(identity, enabled, signal) {
      if (access?.canManageTenant !== true || access.canSetEnabled !== true) throw new MentionAvailabilityRejected('Changing availability is unavailable in this workspace.');
      if (!access.operationsUrl) {
        const previous = await read('detail', signal, identity.id, false) as Record<string, unknown>;
        const saved = parseMentionDetail(previous, identity.id);
        if (saved.key !== identity.key) throw new MentionAvailabilityRejected('Reload the current mention before changing availability.');
        local.set(identity.id, { ...structuredClone(previous), is_enabled: enabled });
        return;
      }
      const response = await fetcher(access.operationsUrl + '?' + new URLSearchParams({context:contextKey}), {
        method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({...identity,context:contextKey,kind:'availability',enabled}),signal,
      });
      signal.throwIfAborted();
      if (response.ok && response.status === 204) return;
      const value = await response.json();
      if (value?.outcome === 'rejected') throw new MentionAvailabilityRejected(typeof value.message === 'string' ? value.message : 'The availability change was rejected.');
      if (!response.ok || value?.outcome !== 'accepted') throw new Error('The availability outcome is unconfirmed.');
    },
    async search(id, query, _options, signal) {
      if (access?.canSearch !== true) throw new Error('Search is unavailable in this workspace.');
      const data = await read('search', signal, id, undefined, query) as Record<string, unknown>;
      if (Object.hasOwn(data, 'search')) return parseMentionSearchOptions(data.search).slice(0,5);
      if (!Array.isArray(data.mention_types) || !data.details || typeof data.details !== 'object' || Array.isArray(data.details)) throw new Error('Invalid mention search response.');
      if (deleted.has(id)) throw new Error('The saved mention is no longer available.');
      const saved = parseMentionDetail(local.get(id) ?? (data.details as Record<string, unknown>)[id], id);
      if (!canTestMentionSearch(saved, parseMentionProviders(data.providers), true)) throw new Error('Search is unavailable for this saved type.');
      const samples = data.search_options && typeof data.search_options === 'object' && !Array.isArray(data.search_options) ? data.search_options as Record<string, unknown> : {};
      const options = parseMentionSearchOptions(!saved.providerKey.trim() || saved.providerKey === 'static' ? saved.sourceConfig.options ?? [] : samples[id] ?? []);
      const match = query.trim().toLocaleLowerCase();
      return options.filter(option => `${option.name} ${option.subtitle ?? ''}`.toLocaleLowerCase().includes(match)).slice(0,5);
    },
    async update(identity, input, signal) {
      if (access?.canManageTenant !== true || access.canUpdate !== true) throw new MentionSaveRejected('Saving is unavailable in this workspace.');
      if (!access.operationsUrl) {
        const previous = await read('detail', signal, identity.id, true) as Record<string, unknown>;
        const record = parseMentionDetail(previous, identity.id);
        if (record.key !== identity.key || record.locked || !record.sourceConfigAvailable) throw new MentionSaveRejected('Reload complete mention details before saving.');
        const next = { ...structuredClone(previous), ...structuredClone(input) };
        local.set(identity.id, next);
        return { outcome: 'accepted', record: parseMentionDetail(structuredClone(next), identity.id) };
      }
      const url = access.operationsUrl + '?' + new URLSearchParams({ context: contextKey });
      const response = await fetcher(url, { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ ...identity, context: contextKey, input }), signal });
      const value = await response.json(); signal.throwIfAborted();
      if (value?.outcome === 'rejected') throw new MentionSaveRejected(typeof value.message === 'string' ? value.message : 'The definition was not accepted.');
      if (!response.ok || !['accepted', 'partial'].includes(value?.outcome)) throw new Error('The save outcome is unconfirmed.');
      const record = parseMentionDetail(value.record, identity.id);
      if (record.key !== identity.key) throw new Error('The save response identity does not match.');
      if (value.outcome === 'partial') {
        if (!['rejected', 'unconfirmed'].includes(value.availability)) throw new Error('Invalid partial save outcome.');
        return { outcome: 'partial', record, availability: value.availability, message: typeof value.message === 'string' ? value.message : '' };
      }
      return { outcome: 'accepted', record };
    } };
}
