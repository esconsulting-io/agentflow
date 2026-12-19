import{nextTick,ref,shallowRef}from'vue';
export function skillsActiveElement():HTMLElement|null{let active:Element|null=document.activeElement;while(active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;return active instanceof HTMLElement?active:null;}
interface LeaveHost{owner():string;dirty():boolean;blocked():boolean;name():string;discard():void}
export function createSkillsLeaveController(host:LeaveHost){
 const confirmation=shallowRef<{name:string;source:HTMLElement|null}|null>(null),notice=ref('');
 let pending:{owner:string;source:HTMLElement|null;action:()=>void|Promise<void>;resolve:(value:boolean)=>void;reject:(error:unknown)=>void}|null=null,alive=true;
 async function request(action:()=>void|Promise<void>,source=skillsActiveElement()):Promise<boolean>{
  if(!alive)return false;if(host.blocked()){notice.value='Finish checking the current skill change before leaving.';return false;}
  if(pending)return false;if(!host.dirty()){await action();return true;}
  return new Promise<boolean>((resolve,reject)=>{pending={owner:host.owner(),source,action,resolve,reject};confirmation.value={name:host.name(),source};});
 }
 async function decide(discard:boolean){const current=pending;if(!current)return;pending=null;confirmation.value=null;
  if(discard&&alive&&current.owner===host.owner()&&!host.blocked()){host.discard();try{await current.action();current.resolve(true);}catch(error){current.reject(error);}return;}
  current.resolve(false);await nextTick();if(!alive||current.owner!==host.owner())return;const active=skillsActiveElement(),source=current.source;
  if(active&&active!==document.body&&active!==source&&!active.closest('[data-acorn-confirmation-dialog-content]'))return;
  if(source?.isConnected&&source.getClientRects().length&&!source.closest('[inert],[hidden]'))source.focus({preventScroll:true});
 }
 function retire(){const current=pending;pending=null;confirmation.value=null;current?.resolve(false);notice.value='';}
 function dispose(){retire();alive=false;}
 return{confirmation,notice,request,decide,retire,dispose};
}
