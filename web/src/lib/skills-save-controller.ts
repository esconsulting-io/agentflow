import { computed, shallowRef, triggerRef } from 'vue';
import { prepareSkillsDraft } from './skills-draft.ts';
import type { SkillsDraft, SkillsEditorView } from './skills-draft.ts';
import { SkillsSaveError, skillsSaveIntent, skillsSavedMatches } from './skills-save.ts';
import type { SkillsSaveIntent } from './skills-save.ts';
import type { SkillsCompanionView, SkillsDetail } from './skills.ts';
import type { SkillsRepository } from './skills-repository.ts';

interface SaveOperation {
  id: number;
  editorToken: number;
  intent: SkillsSaveIntent;
  owner: SkillsRepository;
  phase: 'pending'|'checking'|'unconfirmed'|'rejected'|'conflict'|'confirmed';
  knownId: string | null;
  writeAccepted: boolean;
  recordConfirmed: boolean;
  error: string;
}
interface SaveHost {
  repository: () => SkillsRepository;
  view: () => SkillsCompanionView | null;
  open: () => boolean;
  setView: (view: SkillsCompanionView) => void;
  ready: (detail: SkillsDetail, owner: SkillsRepository) => SkillsCompanionView;
  editor: (mode:'create'|'edit', draft:SkillsDraft, id:string|null, key:string, revision:number|null) => SkillsEditorView;
  invalidate: () => void;
}
export function createSkillsSaveController(host: SaveHost) {
  const operation = shallowRef<SaveOperation|null>(null), history: SaveOperation[] = [];
  let sequence = 0;
  const locked = computed(() => Boolean(operation.value && ['pending','checking','unconfirmed'].includes(operation.value.phase)));
  function update(op: SaveOperation, patch: Partial<SaveOperation>) { Object.assign(op,patch);if (operation.value === op) triggerRef(operation); }
  function active(op: SaveOperation) {
    const view = host.view(), editor = view?.editor;
    return view && editor && host.open() && editor.token === op.editorToken && editor.contextKey === op.intent.contextKey && host.repository().key === op.intent.contextKey ? {view,editor} : null;
  }
  function edit(op: SaveOperation, patch: Partial<SkillsEditorView>) { const value = active(op);if (value) host.setView({...value.view,editor:{...value.editor,...patch}}); }
  function unconfirmed(op: SaveOperation, message: string, different = false) {
    update(op,{phase:'unconfirmed',error:message});
    edit(op,{busy:true,status:'',error:message,recovery:{kind:'unconfirmed',pending:false,check:()=>{void check(op);},...(different?{reload:()=>{void reload(op);}}:{})}});
  }
  async function read(op: SaveOperation) {
    const signal = new AbortController().signal;
    const detail = op.knownId ? await op.owner.retrieve(op.knownId,signal) : await op.owner.findByName(op.intent.canonicalName,signal);
    const draft = await prepareSkillsDraft(detail,(path,signal)=>op.owner.content(detail.id,path,signal),signal);
    return {detail,draft};
  }
  async function check(op = operation.value) {
    if (!op || op.phase === 'pending' || op.phase === 'checking' || op.phase === 'confirmed') return;
    update(op,{phase:'checking'});edit(op,{busy:true,status:'Checking saved state…',recovery:{kind:'unconfirmed',pending:true,check:()=>{void check(op);}}});
    try {
      const {detail,draft} = await read(op);
      if (!skillsSavedMatches(detail,draft.files,op.intent)) { unconfirmed(op,'Saved values differ from this draft. Reload current values to replace your local edits.',true);return; }
      update(op,{knownId:detail.id,phase:'confirmed',recordConfirmed:true,error:''});
      if (active(op)) host.setView(host.ready(detail,op.owner));
      if (host.repository().key === op.intent.contextKey) host.invalidate();
    } catch { unconfirmed(op,'Couldn’t confirm saved state. Check saved state before continuing.'); }
  }
  async function reload(op: SaveOperation) {
    if (op.phase === 'checking' || op.phase === 'pending') return;
    const prior = op.phase;
    update(op,{phase:'checking'});edit(op,{busy:true,status:'Loading current values…',recovery:{kind:prior==='conflict'?'conflict':'unconfirmed',pending:true,reload:()=>{void reload(op);}}});
    try {
      const {detail,draft} = await read(op), value = active(op);
      update(op,{knownId:detail.id,phase:prior==='conflict'?'rejected':'confirmed',recordConfirmed:true,error:''});
      if (value) host.setView({...host.ready(detail,op.owner),editor:host.editor('edit',draft,detail.id,op.intent.contextKey,detail.revision)});
      if (host.repository().key === op.intent.contextKey) host.invalidate();
    } catch {
      update(op,{phase:prior==='conflict'?'conflict':'unconfirmed'});
      edit(op,{busy:prior!=='conflict',status:'',error:'Couldn’t reload current values. Try again.',recovery:{kind:prior==='conflict'?'conflict':'unconfirmed',pending:false,reload:()=>{void reload(op);},...(prior!=='conflict'?{check:()=>{void check(op);}}:{})}});
    }
  }
  async function save(token: number) {
    const view = host.view(), editor = view?.editor;
    if (!view || !editor || !host.open() || editor.token !== token || editor.busy || editor.recovery || locked.value || editor.contextKey !== host.repository().key) return;
    let intent: SkillsSaveIntent;
    try { intent = skillsSaveIntent(editor); }
    catch(error) { host.setView({...view,editor:{...editor,error:error instanceof Error?error.message:'Invalid file bundle.'}});return; }
    const op: SaveOperation = {id:++sequence,editorToken:token,intent,owner:host.repository(),phase:'pending',knownId:intent.targetId,writeAccepted:false,recordConfirmed:false,error:''};
    history.push(op);operation.value = op;edit(op,{busy:true,error:'',status:'Saving skill…',recovery:undefined});
    try {
      const payload = structuredClone(intent.payload), signal = new AbortController().signal;
      const detail = intent.operation === 'create' ? await op.owner.create(payload,signal) : await op.owner.update(intent.targetId!,payload,signal);
      update(op,{knownId:detail.id,writeAccepted:true,phase:'unconfirmed'});await check(op);
    } catch(error) {
      if (!(error instanceof SkillsSaveError) || error.outcome === 'unknown') { unconfirmed(op,'The save may have completed. Check saved state before continuing.');return; }
      const conflict = error.status === 409 && intent.operation === 'update';
      update(op,{phase:conflict?'conflict':'rejected',error:error.message});
      edit(op,{busy:false,status:'',error:conflict?error.message:`Unable to save skill. ${error.message}`,recovery:conflict?{kind:'conflict',pending:false,reload:()=>{void reload(op);}}:undefined});
    }
  }
  return {operation,history,locked,save,check};
}
