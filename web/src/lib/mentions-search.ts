import { computed, onScopeDispose, shallowRef, watch } from 'vue';
import type { MentionProvider, MentionSearchOption, MentionTypeDetail, MentionsRepository } from './mentions-repository';
export interface MentionSearchTarget { repository: MentionsRepository; record: MentionTypeDetail; providers: readonly MentionProvider[] }
export interface MentionSearchRun { contextKey: string; id: string; key: string; isSystem: boolean; query: string; generation: number }
export interface MentionSearchView {
  query: string; phase: 'idle' | 'loading' | 'results' | 'empty' | 'error';
  submitted: MentionSearchRun | null; options: readonly MentionSearchOption[]; error: string;
}
export interface MentionSearch {
  readonly available: boolean; readonly view: MentionSearchView;
  setQuery(query: string): void; run(): Promise<void>; reset(): void;
}
export function canTestMentionSearch(record: MentionTypeDetail, providers: readonly MentionProvider[], callback: boolean): boolean {
  return callback && record.enabled && providers.some(provider => provider.key === record.providerKey && provider.genericSearchAvailable !== false);
}
const initial = (): MentionSearchView => ({ query: '', phase: 'idle', submitted: null, options: [], error: '' });
export function useMentionSearch(target: () => MentionSearchTarget | null): MentionSearch {
  const state = shallowRef<MentionSearchView>(initial());
  let generation = 0, pending: AbortController | null = null;
  const available = computed(() => { const owner=target();return Boolean(owner && canTestMentionSearch(owner.record,owner.providers,Boolean(owner.repository.search))); });
  function reset() { generation++;pending?.abort();pending=null;state.value=initial(); }
  function current(run: MentionSearchRun, request: AbortController, owner: MentionSearchTarget): boolean {
    const now=target();
    return !request.signal.aborted && request===pending && run.generation===generation && now?.repository===owner.repository && now.repository.contextKey===run.contextKey && now.record===owner.record && now.record.id===run.id && now.record.key===run.key && available.value;
  }
  watch(target, reset, { flush: 'sync' });
  onScopeDispose(reset);
  return {
    get available(){return available.value;},get view(){return state.value;},
    setQuery(query){state.value={...state.value,query};},reset,
    async run() {
      const owner=target();if(!owner || !available.value || !owner.repository.search)return;
      pending?.abort();const request=pending=new AbortController();
      const run: MentionSearchRun={contextKey:owner.repository.contextKey,id:owner.record.id,key:owner.record.key,isSystem:owner.record.isSystem,query:state.value.query,generation:++generation};
      state.value={...state.value,submitted:run,phase:'loading',options:[],error:''};
      try {
        const options=await owner.repository.search(run.id,run.query,{limit:5},request.signal);
        if(!current(run,request,owner))return;
        state.value={...state.value,phase:options.length?'results':'empty',options:structuredClone(options),error:''};
      } catch {
        if(current(run,request,owner)) state.value={...state.value,phase:'error',options:[],error:'Couldn’t search mention options. Try again.'};
      }
    },
  };
}
