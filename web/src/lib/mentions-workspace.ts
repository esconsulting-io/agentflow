import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue';
import type { MentionConsumerInvalidation, MentionProvider, MentionsHost, MentionsRepository, MentionsSort, MentionsSortField, MentionTypeSummary, MentionTypeDetail, MentionsCompanionView } from './mentions-repository';
import { visibleMentionTypes } from './mentions-repository.ts';
import { useMentionMutations } from './mentions-mutations.ts';
import { useMentionSearch } from './mentions-search.ts';
import { useMentionAvailability } from './mentions-availability.ts';
import { useMentionDeletion } from './mentions-delete.ts';
import { useMentionCreation } from './mentions-create.ts';
import { retryRead } from './read-recovery.ts';

type ReadState = 'loading' | 'ready' | 'error';
export function useMentionsWorkspace(repository: () => MentionsRepository, resolved: () => boolean, invalidated: (event: MentionConsumerInvalidation) => void = () => {}, deleted: () => void = () => {}) {
  const host = shallowRef<MentionsHost | null>(null), hostError = ref(false);
  const records = shallowRef<MentionTypeSummary[]>([]), providers = shallowRef<MentionProvider[]>([]);
  const state = ref<ReadState>('loading'), providerState = ref<ReadState>('loading');
  const query = ref(''), sort = ref<MentionsSort>({ field: 'label', direction: 'asc' });
  const rows = computed(() => visibleMentionTypes(records.value, providers.value, query.value, sort.value));
  const selected = shallowRef<MentionTypeSummary | null>(null), detail = shallowRef<MentionTypeDetail | null>(null);
  const panelOpen = ref(false), detailState = ref<ReadState>('loading');
  let detailRead: AbortController | null = null;
  function invalidate(record: Pick<MentionTypeSummary,'id'|'key'>, reason: MentionConsumerInvalidation['reason']) {
    search.reset(); invalidated({ contextKey:repository().contextKey,id:record.id,key:record.key,reason,invalidate:['manifest','search'] });
  }
  const mutations = useMentionMutations(repository, () => host.value, record => {
    records.value = records.value.map(row => row.id === record.id ? { ...record } : row);
    if (selected.value?.id === record.id) { selected.value = { ...record }; detail.value = record; }
    invalidate(record,'definition');
  }, id => availability.lockedId(id) || deletion.lockedId(id));
  const availability = useMentionAvailability(repository, () => host.value,
    () => mutations.view ? {id:mutations.view.baseline.id,locked:mutations.locked} : null,
    (record,owner) => {
      if(owner!==repository())return;
      records.value=records.value.map(row=>row.id===record.id&&row.key===record.key?{...row,enabled:record.enabled}:row);
      if(detail.value?.id===record.id&&detail.value.key===record.key) detail.value={...detail.value,enabled:record.enabled};
      invalidate(record,'availability');
    });
  const deletion = useMentionDeletion(repository, () => host.value,
    () => mutations.view?.baseline ?? detail.value,
    id => availability.lockedId(id) || Boolean(mutations.view?.baseline.id === id && ['saving','checking','partial','unconfirmed','different'].includes(mutations.view.phase)),
    (target,inventory) => {
      if(repository()!==target.owner)return;
      invalidate(target,'delete'); deleted();
      records.value=inventory;state.value='ready';listRead?.abort();detailRead?.abort();
      mutations.cancel();panelOpen.value=false;
    });
  const creation=useMentionCreation(repository,()=>host.value,()=>mutations.locked||availability.locked||deletion.locked,record=>{
    detailRead?.abort();records.value=[...records.value.filter(row=>row.id!==record.id),record];
    selected.value=record;detail.value=record;detailState.value='ready';panelOpen.value=true;invalidate(record,'create');
  });
  const displayedDetail = computed(() => detail.value && availability.entry(detail.value) ? {...detail.value,enabled:availability.displayed(detail.value)} : detail.value);
  let forceSourceConfig = false;
  const search = useMentionSearch(() => panelOpen.value && host.value?.state === 'ready' && host.value.canSearch === true && providerState.value === 'ready' && detailState.value === 'ready' && detail.value && selected.value && detail.value.id === selected.value.id && detail.value.key === selected.value.key && !creation.view && !mutations.view && !availability.lockedId(detail.value.id)
    ? { repository: repository(), record: detail.value!, providers: providers.value } : null);
  const companion = computed<MentionsCompanionView | null>(() => creation.view ? {
    contextKey:repository().contextKey,id:`new:${creation.view.nonce}`,key:'',title:'New mention',state:'ready',detail:null,
    providers:providers.value,canManageTenant:host.value?.canManageTenant??null,creation,
  } : selected.value ? {
    contextKey: repository().contextKey, id: selected.value.id, key: selected.value.key,
    title: detail.value?.id === selected.value.id ? detail.value.label : selected.value.label,
    state: detailState.value, detail: detail.value?.id === selected.value.id ? displayedDetail.value : null,
    providers: providers.value, canManageTenant: host.value?.canManageTenant ?? null,
    mutations, availability, deletion, search, reloadSourceConfig: () => { void loadDetail(true); },
  } : null);
  async function loadDetail(completeSource = false) {
    if (!selected.value || !panelOpen.value || host.value?.state !== 'ready' || mutations.locked) return;
    mutations.cancel(); forceSourceConfig ||= completeSource;
    detailRead?.abort(); const request = detailRead = new AbortController(), owner = repository(), generation = epoch;
    const id = selected.value.id, includeSourceConfig = forceSourceConfig || !selected.value.isSystem;
    detail.value = null; detailState.value = 'loading';
    try {
      const result = await retryRead(signal => owner.retrieve(id, { includeSourceConfig }, signal), request.signal);
      if (request !== detailRead || request.signal.aborted || generation !== epoch || !panelOpen.value || selected.value?.id !== id) return;
      if (result.id !== id || result.key !== selected.value.key) throw new Error('Mention identity mismatch.');
      detail.value = result; detailState.value = 'ready';
    } catch { if (request === detailRead && !request.signal.aborted && generation === epoch && panelOpen.value && selected.value?.id === id) detailState.value = 'error'; }
  }
  function openCreate(){if(mutations.locked||availability.locked||deletion.locked||!creation.open())return false;mutations.cancel();deletion.retire();detailRead?.abort();selected.value=null;detail.value=null;panelOpen.value=true;return true;}
  function select(row: MentionTypeSummary) { if (mutations.locked || availability.locked || deletion.locked || creation.locked) return false; creation.cancel();deletion.retire(); mutations.cancel(); forceSourceConfig = false; selected.value = row; panelOpen.value = true; void loadDetail(); return true; }
  function closeDetail() { if (!panelOpen.value || mutations.locked || availability.locked || deletion.locked || creation.locked) return false; creation.cancel();deletion.retire(); mutations.cancel(); panelOpen.value = false; detailRead?.abort(); detailRead = null; return true; }
  function afterDetailClose() { if (!panelOpen.value) { selected.value = null; detail.value = null; } }
  let epoch = 0, hostRead: AbortController | null = null, listRead: AbortController | null = null, providerRead: AbortController | null = null;

  async function loadList() {
    if (host.value?.state !== 'ready' || !resolved()) return;
    listRead?.abort(); const request = listRead = new AbortController(), owner = repository(), generation = epoch;
    state.value = 'loading'; records.value = [];
    try {
      const result = await owner.list({ enabledOnly: false }, request.signal);
      if (request !== listRead || request.signal.aborted || generation !== epoch) return;
      records.value = result; state.value = 'ready';
    } catch { if (request === listRead && !request.signal.aborted && generation === epoch) state.value = 'error'; }
  }
  async function loadProviders() {
    if (host.value?.state !== 'ready' || !resolved()) return;
    providerRead?.abort(); const request = providerRead = new AbortController(), owner = repository(), generation = epoch;
    providerState.value = 'loading';
    try {
      const result = await owner.providers(request.signal);
      if (request !== providerRead || request.signal.aborted || generation !== epoch) return;
      providers.value = result; providerState.value = 'ready';
    } catch { if (request === providerRead && !request.signal.aborted && generation === epoch) providerState.value = 'error'; }
  }
  async function loadHost(silent = false, force = false) {
    hostRead?.abort(); listRead?.abort(); providerRead?.abort(); detailRead?.abort(); epoch++;
    if (!silent) {
      creation.retire();deletion.retire();mutations.reset(); forceSourceConfig = false; panelOpen.value = false; selected.value = null; detail.value = null;
      host.value = null; hostError.value = false; records.value = []; providers.value = [];
      state.value = 'loading'; providerState.value = 'loading';
    }
    if (!resolved()) { host.value = { state: 'target-selection', canManageTenant: null }; return; }
    const request = hostRead = new AbortController(), owner = repository(), generation = epoch;
    try {
      if (owner.hostAndSnapshot && !force) {
        const result = await owner.hostAndSnapshot(request.signal);
        if (request !== hostRead || request.signal.aborted || generation !== epoch) return;
        host.value = result.host;
        hostError.value = false;
        if (result.host.state === 'ready') {
          if (result.records !== undefined) { records.value = result.records; state.value = 'ready'; }
          else { records.value = []; state.value = 'error'; }
          if (result.providers !== undefined) { providers.value = result.providers; providerState.value = 'ready'; }
          else { providerState.value = 'error'; }
        }
        return;
      }
      const result = await owner.host(request.signal);
      if (request !== hostRead || request.signal.aborted || generation !== epoch) return;
      host.value = result;
      hostError.value = false;
      if (result.state === 'ready') { void loadList(); void loadProviders(); }
    } catch { if (request === hostRead && !request.signal.aborted && generation === epoch) hostError.value = true; }
  }
  async function verifyHost() {
    hostRead?.abort();const request=hostRead=new AbortController(),owner=repository(),generation=epoch;
    try{const result=await owner.host(request.signal);if(owner===repository()&&request===hostRead&&!request.signal.aborted&&generation===epoch){host.value=result;hostError.value=false;}}
    catch{if(owner===repository()&&request===hostRead&&!request.signal.aborted&&generation===epoch)hostError.value=true;}
  }
  function changeSort(field: MentionsSortField) {
    sort.value = sort.value?.field === field ? sort.value.direction === 'asc' ? { field, direction: 'desc' } : null : { field, direction: 'asc' };
  }
  watch(repository,(owner,_,cleanup)=>{
    const unsubscribe=owner.subscribeHost?.(value=>{if(owner!==repository())return;host.value=value;if(value.state!=='ready'||value.canSearch!==true)search.reset();});
    if(unsubscribe)cleanup(unsubscribe);
  },{immediate:true});
  watch([repository, resolved], () => {
    query.value = ''; sort.value = { field: 'label', direction: 'asc' };
    const owner = repository();
    const cachedHost = resolved() ? owner.cachedHost?.() ?? null : null;
    const cachedSnapshot = cachedHost ? owner.cachedSnapshot?.() ?? null : null;
    if (cachedHost && cachedSnapshot) {
      creation.retire(); deletion.retire(); mutations.reset(); forceSourceConfig = false; panelOpen.value = false; selected.value = null; detail.value = null;
      host.value = cachedHost; hostError.value = false;
      records.value = cachedSnapshot.records; providers.value = cachedSnapshot.providers;
      state.value = 'ready'; providerState.value = 'ready';
      void loadHost(true);
    } else {
      void loadHost(false);
    }
  }, { immediate: true });
  onScopeDispose(() => { mutations.reset(); epoch++; hostRead?.abort(); listRead?.abort(); providerRead?.abort(); detailRead?.abort(); });
  return { host, hostError, records, providers, state, providerState, query, sort, rows, loadHost, verifyHost, loadList, loadProviders, changeSort,
    selected, detail, panelOpen, detailState, companion, select, openCreate, closeDetail, afterDetailClose, loadDetail, mutations, availability, deletion, creation };
}
