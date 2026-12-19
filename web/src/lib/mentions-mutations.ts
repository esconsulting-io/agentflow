import { computed, shallowRef } from 'vue';
import { buildMentionDraft, buildMentionSaveInput, mentionDrawerConfig, mentionDraftDirty, mentionDraftErrors, type MentionDraft } from './mentions-draft.ts';
import { MentionSaveRejected, type MentionsHost, type MentionsRepository, type MentionTypeDetail, type MentionUpdateInput } from './mentions-repository.ts';
export type MentionSavePhase = 'idle' | 'saving' | 'checking' | 'error' | 'partial' | 'unconfirmed' | 'different';
export interface MentionSaveOperation {
  id: string; key: string; contextKey: string; operationId: string; submitted: MentionUpdateInput;
  owner: MentionsRepository; baseline: MentionTypeDetail;
}
export interface MentionEditView {
  baseline: MentionTypeDetail; baselineDraft: MentionDraft; draft: MentionDraft; revision: number;
  phase: MentionSavePhase; message: string; operation: MentionSaveOperation | null;
  accepted: MentionTypeDetail | null; saved: MentionTypeDetail | null;
}
export interface MentionMutations {
  readonly view: MentionEditView | null; readonly locked: boolean; readonly busy: boolean;
  readonly dirty: boolean; readonly canSave: boolean; readonly writeAvailable: boolean; readonly writeReason?: string;
  open(record: MentionTypeDetail): boolean; change(draft: MentionDraft): void; clear(): void; cancel(): boolean;
  save(): Promise<void>; check(): Promise<void>; useSaved(): void; continueEditing(): void;
  requestLeave(): Promise<boolean>; reset(): void;
}
function canonical(value: unknown): string {
  const ordered = (item: unknown): unknown => Array.isArray(item) ? item.map(ordered) : item && typeof item === 'object'
    ? Object.fromEntries(Object.entries(item).sort(([a],[b]) => a.localeCompare(b)).map(([key,value]) => [key,ordered(value)])) : item;
  return JSON.stringify(ordered(value));
}
export function mentionMetadata(record: MentionTypeDetail): MentionUpdateInput {
  return { label: record.label, description: record.description, trigger: record.trigger, icon: record.icon, icon_color: record.iconColor,
    provider_key: record.providerKey, source_config: structuredClone(record.sourceConfig), display_config: structuredClone(record.displayConfig),
    hover_config: structuredClone(record.hoverConfig), enrichment_config: structuredClone(record.enrichmentConfig), drawer_config: structuredClone(record.drawerConfig) };
}
function rebase(entry: MentionEditView, saved: MentionTypeDetail) {
  const baselineDraft=buildMentionDraft(saved),draft=structuredClone(baselineDraft);
  for(const field of ['label','description','trigger','icon','iconColor'] as const) {
    if(entry.draft[field]!==entry.baselineDraft[field]) draft[field]=entry.draft[field];
  }
  if(canonical(entry.draft.choices)!==canonical(entry.baselineDraft.choices)) draft.choices=structuredClone(entry.draft.choices);
  if(canonical(mentionDrawerConfig(entry.draft))!==canonical(mentionDrawerConfig(entry.baselineDraft))) {
    draft.clickAction=entry.draft.clickAction;draft.clickUrlTemplate=entry.draft.clickUrlTemplate;draft.drawerEdited=true;
  }
  return {baseline:structuredClone(saved),baselineDraft,draft};
}
export function useMentionMutations(repository: () => MentionsRepository, access: () => MentionsHost | null, accept: (record: MentionTypeDetail) => void, blocked: (id: string) => boolean = () => false): MentionMutations {
  const session = shallowRef<MentionEditView | null>(null);
  const journals = new Map<string, MentionEditView>();
  const key = (context: string, id: string) => JSON.stringify([context,id]);
  const busy = computed(() => ['saving','checking'].includes(session.value?.phase ?? ''));
  const locked = computed(() => ['saving','checking','partial','unconfirmed','different'].includes(session.value?.phase ?? '') || Boolean(session.value && blocked(session.value.baseline.id)));
  const dirty = computed(() => Boolean(session.value && mentionDraftDirty(session.value.draft,session.value.baselineDraft)));
  const writeAvailable = computed(() => access()?.state === 'ready' && access()?.canManageTenant === true && access()?.canUpdate === true && Boolean(repository().update));
  const canSave = computed(() => Boolean(session.value && writeAvailable.value && !blocked(session.value.baseline.id) && !locked.value && dirty.value && !Object.keys(mentionDraftErrors(session.value.draft)).length));
  function patch(patch: Partial<MentionEditView>) { if(session.value) session.value={...session.value,...patch}; }
  function current(operation: MentionSaveOperation) { return session.value?.operation === operation && repository() === operation.owner && repository().contextKey === operation.contextKey; }
  function assertIdentity(record: MentionTypeDetail, operation: MentionSaveOperation) {
    if(record.id !== operation.id || record.key !== operation.key || !record.sourceConfigAvailable) throw new Error('Saved state identity or complete configuration is unavailable.');
  }
  function finish(record: MentionTypeDetail, operation: MentionSaveOperation) {
    if(!current(operation)) return;
    journals.delete(key(operation.contextKey,operation.id)); accept(structuredClone(record)); session.value=null;
  }
  async function readSaved(operation: MentionSaveOperation) {
    if(!current(operation)) return;
    patch({phase:'checking',message:'Checking saved state…'});
    try {
      const saved=await operation.owner.retrieve(operation.id,{includeSourceConfig:true},new AbortController().signal);
      if(!current(operation)) return;
      assertIdentity(saved,operation);
      const actual=canonical(mentionMetadata(saved));
      const expected=canonical(session.value!.accepted ? mentionMetadata(session.value!.accepted) : operation.submitted);
      if(actual===expected) { finish(saved,operation); return; }
      if(!session.value!.accepted && actual===canonical(mentionMetadata(operation.baseline))) {
        patch({...rebase(session.value!,saved),revision:session.value!.revision+1,phase:'error',operation:null,accepted:null,saved:null,message:'No saved change was found. Your draft is ready to save again.'});
        journals.delete(key(operation.contextKey,operation.id)); return;
      }
      patch({saved:structuredClone(saved),phase:'different',message:'Saved values need review. Check them before continuing.'});
    } catch {
      if(current(operation)) patch({phase:'unconfirmed',message:'Couldn’t check saved state. The save outcome is still unconfirmed.'});
    }
  }
  const controller: MentionMutations = {
    get view(){return session.value;},get locked(){return locked.value;},get busy(){return busy.value;},get dirty(){return dirty.value;},
    get writeAvailable(){return writeAvailable.value;},get canSave(){return canSave.value;},
    get writeReason(){return repository().mode==='preview'?'Saving is unavailable in this workspace.':access()?.canManageTenant===null?'Verify your session before saving.':access()?.canManageTenant===false?'Management permission is required to save mentions.':'Saving is currently unavailable.';},
    open(record) {
      if(locked.value || blocked(record.id) || access()?.canManageTenant!==true || record.locked || !record.sourceConfigAvailable) return false;
      const retained=journals.get(key(repository().contextKey,record.id));
      if(retained?.operation?.owner===repository()) { session.value=retained; return true; }
      const baseline=structuredClone(record),baselineDraft=buildMentionDraft(record);
      session.value={baseline,baselineDraft,draft:structuredClone(baselineDraft),revision:0,phase:'idle',message:'',operation:null,accepted:null,saved:null};return true;
    },
    change(draft) { if(!session.value || locked.value) return;patch({draft,phase:'idle',message:''}); },
    clear() { if(!session.value || locked.value)return;patch({draft:structuredClone(session.value.baselineDraft),revision:session.value.revision+1,phase:'idle',message:''}); },
    cancel() { if(locked.value)return false;session.value=null;return true; },
    async save() {
      if(!canSave.value || !session.value)return;
      const owner=repository(),entry=session.value;
      const operation: MentionSaveOperation={id:entry.baseline.id,key:entry.baseline.key,contextKey:owner.contextKey,operationId:crypto.randomUUID(),submitted:structuredClone(buildMentionSaveInput(entry.draft)),owner,baseline:structuredClone(entry.baseline)};
      patch({phase:'saving',message:'Saving mention…',operation,saved:null,accepted:null});
      try {
        const result=await owner.update!({id:operation.id,key:operation.key,operationId:operation.operationId},structuredClone(operation.submitted),new AbortController().signal);
        assertIdentity(result.record,operation);
        if(!current(operation)) {
          const retained=journals.get(key(operation.contextKey,operation.id));
          if(retained?.operation===operation) journals.set(key(operation.contextKey,operation.id),{...retained,accepted:structuredClone(result.record),phase:result.outcome==='partial'?'partial':'unconfirmed'});
          return;
        }
        patch({accepted:structuredClone(result.record)});
        if(result.outcome==='partial') {
          patch({phase:'partial',message:`Definition changes were accepted. Availability could not be confirmed: the secondary update ${result.availability==='rejected'?'was rejected':'has an unconfirmed response'}. Check saved state before continuing.`});return;
        }
        await readSaved(operation);
      } catch(error) {
        if(!current(operation))return;
        if(error instanceof MentionSaveRejected) patch({phase:'error',message:error.message,operation:null});
        else patch({phase:'unconfirmed',message:'The save outcome is unconfirmed. Check saved state before trying again.'});
      }
    },
    async check() { const operation=session.value?.operation;if(!operation || busy.value || !current(operation))return;await readSaved(operation); },
    useSaved() { const entry=session.value;if(entry?.phase==='different'&&entry.saved&&entry.operation)finish(entry.saved,entry.operation); },
    continueEditing() {
      const entry=session.value;if(entry?.phase!=='different'||!entry.saved||!entry.operation)return;
      accept(structuredClone(entry.saved));journals.delete(key(entry.operation.contextKey,entry.operation.id));
      patch({...rebase(entry,entry.saved),revision:entry.revision+1,operation:null,accepted:null,saved:null,phase:'idle',message:''});
    },
    async requestLeave() { return !locked.value; },
    reset() {
      const entry=session.value;
      if(entry?.operation && locked.value) journals.set(key(entry.operation.contextKey,entry.operation.id),{...entry,phase:'unconfirmed',message:'The previous save needs a saved-state check.'});
      session.value=null;
    },
  };
  return controller;
}
