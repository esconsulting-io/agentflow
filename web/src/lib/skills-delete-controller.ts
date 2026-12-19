import{computed,nextTick,shallowRef}from'vue';
import{SkillsDeleteError}from'./skills-delete.ts';
import type{SkillsRepository}from'./skills-repository.ts';
import type{SkillsCompanionView,SkillsRecord}from'./skills.ts';
import type{SkillsEditorView}from'./skills-draft.ts';
interface DeleteOperation{owner:SkillsRepository;id:string;name:string;editorToken:number;source:HTMLElement;phase:'confirm'|'pending'|'checking'|'rejected'|'unconfirmed';error:string}
interface DeleteHost{repository():SkillsRepository;view():SkillsCompanionView|null;open():boolean;locked():boolean;setView(view:SkillsCompanionView):void;confirmed(rows:SkillsRecord[],id:string,name:string):void}
export function createSkillsDeleteController(host:DeleteHost){
 const operation=shallowRef<DeleteOperation|null>(null);
 const locked=computed(()=>Boolean(operation.value&&['pending','checking','unconfirmed'].includes(operation.value.phase)));
 function active(op:DeleteOperation){const view=host.view();return host.open()&&view?.contextKey===op.owner.key&&view.editor?.token===op.editorToken&&host.repository().key===op.owner.key?view:null;}
 function edit(op:DeleteOperation,patch:Partial<SkillsEditorView>){const view=active(op);if(view?.editor)host.setView({...view,editor:{...view.editor,...patch}});}
 function uncertain(op:DeleteOperation){const next={...op,phase:'unconfirmed' as const,error:'Couldn’t confirm deletion. Check deletion before another change.'};operation.value=next;edit(next,{busy:true,error:next.error,status:'',recovery:{kind:'unconfirmed',pending:false,checkLabel:'Check deletion',check:()=>{void check();}}});}
 function request(source:HTMLButtonElement){const view=host.view(),editor=view?.editor;if(!view||!editor||editor.mode!=='edit'||!editor.ownerId||editor.busy||editor.recovery||host.locked()||locked.value)return;operation.value={owner:host.repository(),id:editor.ownerId,name:editor.baseline.name,editorToken:editor.token,source,phase:'confirm',error:''};}
 async function cancel(){const op=operation.value;if(op?.phase!=='confirm')return;operation.value=null;await nextTick();if(op.source.isConnected)op.source.focus({preventScroll:true});}
 async function check(){const op=operation.value;if(!op||!['pending','unconfirmed'].includes(op.phase))return;operation.value={...op,phase:'checking'};edit(op,{status:'Checking deletion…',recovery:{kind:'unconfirmed',pending:true,checkLabel:'Check deletion',check:()=>{void check();}}});
  try{const signal=new AbortController().signal,[rows,present]=await Promise.all([op.owner.list(signal),op.owner.exists(op.id,signal)]);if(present||rows.some(row=>row.id===op.id))throw new Error('Skill is still present.');operation.value=null;if(active(op))host.confirmed(rows,op.id,op.name);}
  catch{uncertain(op);}
 }
 async function confirm(){const op=operation.value;if(op?.phase!=='confirm')return;operation.value={...op,phase:'pending'};edit(op,{busy:true,error:'',status:'Deleting skill…'});
  try{await op.owner.delete(op.id,new AbortController().signal);}catch(error){if(error instanceof SkillsDeleteError&&error.outcome==='rejected'){operation.value={...op,phase:'rejected',error:'Unable to delete skill. Try again.'};edit(op,{busy:false,error:'Unable to delete skill. Try again.',status:'',recovery:undefined});}else uncertain(op);return;}await check();
 }
 return{operation,locked,request,cancel,confirm,check};
}
