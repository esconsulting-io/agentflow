<script setup lang="ts">
import {computed,onBeforeUnmount,onMounted,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import BrandAssetsPage from './BrandAssetsPage.vue';
import BrandProfileEditor from './BrandProfileEditor.vue';
import type {BrandAssetsRepository} from '../../lib/brand-assets';
import type {BrandProfileReplacement,BrandProfileRepository} from '../../lib/brand-profile';
const props=defineProps<{assetsRepository:BrandAssetsRepository;profileRepository:BrandProfileRepository}>();
const assets=ref<InstanceType<typeof BrandAssetsPage>|null>(null),profile=ref<InstanceType<typeof BrandProfileEditor>|null>(null),root=ref<HTMLElement|null>(null);
const busy=computed(()=>Boolean(assets.value?.busy||profile.value?.busy)),requiresLeaveGuard=computed(()=>Boolean(assets.value?.requiresLeaveGuard||profile.value?.requiresLeaveGuard));
const contextBlocked=computed(()=>Boolean(assets.value?.contextBlocked||profile.value?.contextBlocked));
const dialog=ref<'leave'|'signout'|BrandProfileReplacement|null>(null),returnFocus=ref<HTMLElement|null>(null),website=ref(''),retired=ref(false);let decision:((answer:boolean)=>void)|undefined,retiring=false;
const confirmationMessage=computed(()=>dialog.value==='regenerate'?'Replace the saved profile and local profile edits using the saved website? Website and logo drafts will be kept.':dialog.value==='reset'?'Clear the saved brand profile and local profile edits? Saved website/logo URLs and their local drafts will be kept.':'Local asset and profile edits will be discarded. A change already sent may still finish; leaving does not repeat it. Check current values when you return.');
function decide(answer:boolean){dialog.value=null;website.value='';decision?.(answer);decision=undefined;}
function ask(kind: NonNullable<typeof dialog.value>, source?: HTMLElement) {
  if (decision) return Promise.resolve(false);
  const focused = source ?? document.activeElement;
  returnFocus.value = focused instanceof HTMLElement && focused !== document.body
    ? focused
    : root.value?.querySelector<HTMLElement>('h2') ?? null;
  dialog.value = kind;
  return new Promise<boolean>(resolve => { decision = resolve; });
}
function retire(){if(retiring)return;retiring=true;retired.value=true;returnFocus.value=null;decide(false);assets.value?.retire();profile.value?.retire();props.assetsRepository.retire();props.profileRepository.retire();}
async function requestWorkspaceLeave(action:()=>void|Promise<void>,signOut=false){
 const beforeAssets=assets.value,beforeProfile=profile.value;if(!signOut&&busy.value)return false;
 if(requiresLeaveGuard.value&&!await ask(signOut?'signout':'leave'))return false;
 if(beforeAssets!==assets.value||beforeProfile!==profile.value)return false;
 if(signOut)retire();else{assets.value?.discardLocal();profile.value?.discardLocal();}await action();return true;
}
async function replace(kind: BrandProfileReplacement, source: HTMLButtonElement) {
  const editor = profile.value;
  if (!editor || busy.value || contextBlocked.value || assets.value?.phase === 'forbidden') return;
  const before = editor.document;
  if (!before || (kind === 'regenerate' && (!before.websiteKnown || !before.website))) return;
  website.value = before.website ?? '';
  if (!await ask(kind, source)) return;
  if (editor !== profile.value || busy.value || retiring) return;
  await editor.replace(kind);
}
function beforeUnload(event:BeforeUnloadEvent){if(requiresLeaveGuard.value){event.preventDefault();event.returnValue='';}}
watch([()=>assets.value?.phase,()=>profile.value?.phase],phases=>{if(phases.includes('retired'))retire();},{flush:'sync'});
onMounted(()=>window.addEventListener('beforeunload',beforeUnload));onBeforeUnmount(()=>{decide(false);window.removeEventListener('beforeunload',beforeUnload);});
defineExpose({requestWorkspaceLeave,requiresLeaveGuard,contextBlocked});
</script>
<template>
 <AcornText v-if="retired" role="alert"><p>The original Brand session ended. Reopen the workspace.</p></AcornText>
 <div v-else ref="root" class="brand-settings-sections">
  <section aria-label="Brand assets"><BrandAssetsPage ref="assets" :repository="assetsRepository" :external-blocked="Boolean(profile?.contextBlocked||profile?.phase==='forbidden')" @website-saved="profile?.setSavedWebsite($event)" /></section>
  <section aria-label="Brand profile"><BrandProfileEditor ref="profile" :repository="profileRepository" :external-blocked="Boolean(assets?.contextBlocked||assets?.phase==='forbidden')" @replace-request="replace" /></section>
 </div>
 <Teleport to="body"><AcornConfirmationDialog :open="dialog!==null" :final-focus-element="returnFocus" @confirmation-action="decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{dialog==='signout'?'Sign out':dialog==='regenerate'?'Regenerate brand profile':dialog==='reset'?'Reset brand profile':'Leave Brand'}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornStack>
  <AcornText><p data-acorn-confirmation-dialog-message>{{confirmationMessage}}</p></AcornText><AcornText v-if="dialog==='regenerate'"><p>Saved website: {{website}}</p></AcornText>
 </AcornStack></AcornBox></div><footer class="brand-workspace-actions"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>{{dialog==='signout'?'Stay signed in':dialog==='leave'?'Keep editing':'Cancel'}}</button></AcornButton><AcornButton variant="destructive"><button type="button" data-acorn-confirmation-dialog-confirm>{{dialog==='signout'?'Sign out':dialog==='regenerate'?'Replace profile':dialog==='reset'?'Reset profile':'Discard local edits and leave'}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>
.brand-settings-sections { display: grid; gap: var(--acorn-space-2xl); }
.brand-workspace-actions { display:flex; flex-wrap:wrap; gap:var(--acorn-space-sm); }
</style>
