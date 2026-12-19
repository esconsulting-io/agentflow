import { computed, onScopeDispose, shallowRef } from 'vue';
import { buildMentionCreateInput, buildNewMentionDraft, isStaticMentionDraft, mentionDraftDirty, mentionDraftErrors, type MentionDraft } from './mentions-draft.ts';
import { MentionCreateRejected, type MentionCreateInput, type MentionsHost, type MentionsRepository, type MentionTypeDetail } from './mentions-repository.ts';
export interface MentionCreateOperation { owner: MentionsRepository; contextKey: string; nonce: string; operationId: string; input: MentionCreateInput }
export interface MentionCreateView {
  owner: MentionsRepository; contextKey: string; nonce: string; baseline: MentionDraft; draft: MentionDraft; revision: number;
  phase: 'idle'|'creating'|'checking'|'error'|'unconfirmed'; message: string;
  operation: MentionCreateOperation|null; knownId: string|null;
}
export interface MentionCreation {
  readonly view: MentionCreateView|null; readonly dirty: boolean; readonly locked: boolean; readonly busy: boolean;
  readonly reason: string; readonly canCreate: boolean;
  open(): boolean; change(draft: MentionDraft): void; cancel(): boolean; submit(): Promise<void>; check(): Promise<void>; retire(): void;
}
export function useMentionCreation(repository:()=>MentionsRepository, access:()=>MentionsHost|null, blocked:()=>boolean,
  accepted:(record:MentionTypeDetail)=>void):MentionCreation {
  const state=shallowRef<MentionCreateView|null>(null),journals=new Map<MentionsRepository,MentionCreateView>();let alive=true;
  const view=computed(()=>state.value && state.value.owner===repository() && state.value.contextKey===repository().contextKey ? state.value : null);
  const locked=computed(()=>['creating','checking','unconfirmed'].includes(view.value?.phase??''));
  const busy=computed(()=>['creating','checking'].includes(view.value?.phase??''));
  const dirty=computed(()=>Boolean(view.value&&mentionDraftDirty(view.value.draft,view.value.baseline)));
  const reason=computed(()=>{
    const host=access();if(!host||host.canManageTenant===null)return 'Checking management permission.';
    if(host.canManageTenant!==true)return 'Management permission is required to create mentions.';
    if(host.state!=='ready'||host.canCreate!==true||!repository().create)return repository().mode==='preview'?'Mention type creation is unavailable in this workspace.':'Creation is currently unavailable.';
    if(blocked()||locked.value)return 'Finish checking the current change before creating a mention.';
    return '';
  });
  const canCreate=computed(()=>Boolean(view.value&&!reason.value&&isStaticMentionDraft(view.value.draft)&&!Object.keys(mentionDraftErrors(view.value.draft)).length));
  function patch(next:Partial<MentionCreateView>){if(state.value)state.value={...state.value,...next};}
  function current(op:MentionCreateOperation){return alive&&state.value?.operation===op&&state.value.nonce===op.nonce&&repository()===op.owner&&repository().contextKey===op.contextKey;}
  function uncertain(op:MentionCreateOperation,knownId:string|null,message:string){
    const entry=state.value?.operation===op?state.value:journals.get(op.owner);
    if(!entry||entry.operation!==op)return;
    const next={...entry,knownId,phase:'unconfirmed' as const,message};journals.set(op.owner,next);
    if(state.value?.operation===op)state.value=next;
  }
  async function verify(op:MentionCreateOperation,id:string){
    if(!current(op))return;patch({knownId:id,phase:'checking',message:'Checking created mention…'});
    try{
      const saved=await op.owner.retrieve(id,{includeSourceConfig:true},new AbortController().signal);
      if(!current(op))return;
      if(saved.id!==id||saved.key!==op.input.key||saved.providerKey!=='static'||!saved.sourceConfigAvailable)throw new Error('Created identity is unconfirmed.');
      journals.delete(op.owner);state.value=null;accepted(structuredClone(saved));
    }catch{if(current(op))uncertain(op,id,'The create outcome is unconfirmed. Check creation before trying again.');}
  }
  const controller:MentionCreation={
    get view(){return view.value;},get dirty(){return dirty.value;},get locked(){return locked.value;},get busy(){return busy.value;},get reason(){return reason.value;},get canCreate(){return canCreate.value;},
    open(){
      if(!alive||view.value||reason.value)return false;
      if(state.value)controller.retire();
      const retained=journals.get(repository());if(retained){state.value=retained;return true;}
      const draft=buildNewMentionDraft();state.value={owner:repository(),contextKey:repository().contextKey,nonce:crypto.randomUUID(),baseline:structuredClone(draft),draft,revision:0,phase:'idle',message:'',operation:null,knownId:null};return true;
    },
    change(draft){if(view.value&&!locked.value)patch({draft,phase:'idle',message:''});},
    cancel(){if(locked.value)return false;state.value=null;return true;},
    async submit(){
      if(!canCreate.value||!view.value)return;
      const op:MentionCreateOperation={owner:repository(),contextKey:repository().contextKey,nonce:view.value.nonce,operationId:crypto.randomUUID(),input:structuredClone(buildMentionCreateInput(view.value.draft))};
      patch({operation:op,knownId:null,phase:'creating',message:'Creating mention…'});
      try{
        const receipt=await op.owner.create!({operationId:op.operationId},structuredClone(op.input),new AbortController().signal);
        if(typeof receipt.id!=='string'||!receipt.id.trim())throw new Error('Missing created identity.');
        if(!current(op)){uncertain(op,receipt.id,'The previous creation needs an independent check.');return;}
        await verify(op,receipt.id);
      }catch(error){
        if(!current(op)){uncertain(op,null,'The previous creation needs an independent check.');return;}
        if(error instanceof MentionCreateRejected)patch({phase:'error',message:error.message,operation:null,knownId:null});
        else uncertain(op,null,'The create outcome is unconfirmed. Check creation before trying again.');
      }
    },
    async check(){
      const entry=view.value,op=entry?.operation;if(!entry||entry.phase!=='unconfirmed'||!op||!current(op))return;
      if(entry.knownId){await verify(op,entry.knownId);return;}
      patch({phase:'checking',message:'Checking creation…'});
      try{
        const result=await op.owner.creationOutcome?.({operationId:op.operationId,key:op.input.key},new AbortController().signal);
        if(!current(op))return;
        if(result?.status==='created'&&typeof result.id==='string'&&result.id.trim()){await verify(op,result.id);return;}
        uncertain(op,null,'The original creation is still unconfirmed. Check creation again before trying another create.');
      }catch{if(current(op))uncertain(op,null,'Couldn’t check creation. The outcome is still unconfirmed.');}
    },
    retire(){const entry=state.value;if(entry?.operation&&['creating','checking','unconfirmed'].includes(entry.phase))journals.set(entry.operation.owner,{...entry,phase:'unconfirmed',message:'The previous creation needs an independent check.'});state.value=null;},
  };
  onScopeDispose(()=>{controller.retire();alive=false;});return controller;
}
