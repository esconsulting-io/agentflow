<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import MentionTypesCollection from './MentionTypesCollection.vue';
import { createDemoMentionsRepository } from '../../lib/demo-mentions-repository';
import { mentionsContextKey } from '../../lib/mentions-repository';
import type { MentionsRepository, MentionTypeSummary } from '../../lib/mentions-repository';
import { useMentionsWorkspace } from '../../lib/mentions-workspace';
import type { WorkspaceContext } from '../../lib/workspace-scope';

const props = defineProps<{ context: WorkspaceContext; repository?: MentionsRepository }>();
const region = ref<HTMLElement | null>(null);
const collection = ref<InstanceType<typeof MentionTypesCollection> | null>(null);
const contextKey = computed(() => mentionsContextKey(props.context));
const repository = computed(() => props.repository ?? createDemoMentionsRepository(contextKey.value));
const { host, hostError, providers, state, providerState, query, sort, rows, loadHost, verifyHost, loadList, loadProviders, changeSort,
  panelOpen, companion, select, closeDetail, afterDetailClose: finishClose, loadDetail, mutations, availability, deletion, creation, openCreate:beginCreate } = useMentionsWorkspace(() => repository.value, () => !props.context.path || props.context.path.resolved,
    event => region.value?.dispatchEvent(new CustomEvent('mention-consumers-invalidated',{detail:event,bubbles:true,composed:true})),
    () => {
      const active=document.activeElement;
      restoreFocus=active===document.body || active instanceof HTMLElement && Boolean(active.closest('acorn-panel[label="Mention type editor"],acorn-panel[label="Mention type details"]'));
      returnTarget=null;initialTarget=null;
    });
const panelLabel = computed(() => creation.view ? 'Create mention' : `${companion.value?.title ?? 'Mention type'} details`);
let returnTarget: HTMLElement | null = null, initialTarget: HTMLElement | null = null, restoreFocus = false;
async function selectMention(row: MentionTypeSummary, source: HTMLElement) {
  const owner=repository.value;
  if (mutations.locked || availability.locked || deletion.locked || creation.locked || !await requestLeave() || owner!==repository.value || !source.isConnected) return;
  const trigger = source.matches('tr') ? source : source.closest('tr')?.querySelector<HTMLElement>('[data-acorn-table-identity]') ?? source;
  if (!panelOpen.value) initialTarget = trigger;
  returnTarget = trigger; restoreFocus = false; select(row);
}
async function startCreate(source:HTMLElement){
  const owner=repository.value;if(!await requestLeave()||owner!==repository.value||!source.isConnected)return;
  if(beginCreate()){returnTarget=source;initialTarget=source;restoreFocus=false;}
}
async function closePanel(restoreFromDrawer = false) {
  if (!panelOpen.value || mutations.locked || availability.locked || deletion.locked || creation.locked) return;
  const owner = repository.value;
  const focusTarget = returnTarget;
  if (!await requestLeave() || owner !== repository.value) return;
  const active = document.activeElement;
  restoreFocus = restoreFromDrawer || active instanceof HTMLElement && Boolean(active.closest('acorn-panel[label="Mention type details"],[data-collection-detail="Mention type details"],[data-mention-create]'));
  if (!closeDetail() || !restoreFromDrawer) return;
  await nextTick();
  requestAnimationFrame(() => {
    if (panelOpen.value) return;
    const current = document.activeElement;
    if (current !== document.body && current instanceof HTMLElement && current.getClientRects().length &&
        !current.closest('acorn-panel[label="Mention type details"]')) return;
    if (focusTarget?.isConnected && focusTarget.getClientRects().length && !focusTarget.closest('[inert],[hidden]')) focusTarget.focus({ preventScroll: true });
    else collection.value?.focus();
  });
}
async function closeCreation() {
  const owner = repository.value;
  const target = returnTarget;
  if (!await requestLeave() || owner !== repository.value) return;
  if (!closeDetail()) return;
  void nextTick(() => requestAnimationFrame(() => {
    if (panelOpen.value) return;
    const current = region.value?.querySelector<HTMLElement>('[data-acorn-collection-actions] acorn-button[variant="primary"] > button');
    if (target?.isConnected && target.getClientRects().length) target.focus({ preventScroll: true });
    else if (current) current.focus({ preventScroll: true });
    else collection.value?.focus();
  }));
}
async function afterDetailClose(fallback?: HTMLElement | null) {
  if (panelOpen.value) return;
  const target = returnTarget, first = initialTarget, recover = restoreFocus;
  finishClose(); returnTarget = null; initialTarget = null; restoreFocus = false;
  await nextTick();
  if (panelOpen.value || !recover) return;
  const active = document.activeElement;
  if (active !== document.body && active !== first && active !== target && active !== fallback && !(active instanceof HTMLElement && active.closest('acorn-panel[label="Mention type details"]'))) return;
  if (target?.isConnected && target.getClientRects().length && !target.closest('[inert],[hidden]')) target.focus({ preventScroll: true });
  else collection.value?.focus();
}
watch(contextKey, () => { returnTarget = null; initialTarget = null; restoreFocus = false; });
const requiresLeaveGuard = computed(() => mutations.locked || mutations.dirty || creation.dirty || availability.locked || deletion.locked || creation.locked), contextBlocked = computed(() => mutations.locked || availability.locked || deletion.locked || creation.locked);
const leaveOpen=ref(false), leaveReturn=ref<HTMLElement|null>(null);
let leaveDecision: ((discard:boolean)=>void)|null=null, leavePromise:Promise<boolean>|null=null;
let leaveOwner:MentionsRepository|null=null;
async function decideLeave(discard:boolean){
  const decision=leaveDecision,owner=leaveOwner;leaveDecision=null;
  if(!discard&&owner===repository.value&&(!leaveReturn.value?.isConnected||!leaveReturn.value.getClientRects().length)){
    leaveReturn.value=document.querySelector<HTMLElement>('acorn-panel[label="Mention type editor"] h2,[data-mention-create] h2');await nextTick();
  }
  leaveOpen.value=false;await nextTick();
  if(!discard&&owner===repository.value){
    let active:Element|null=document.activeElement;while(active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;
    if(!active||active===document.body||active instanceof HTMLElement&&!active.getClientRects().length){
      document.querySelector<HTMLElement>('acorn-panel[label="Mention type editor"] h2,[data-mention-create] h2')?.focus({preventScroll:true});
    }
  }
  decision?.(discard);
}
async function requestLeave(intent:'navigate'|'sign-out'='navigate'):Promise<boolean> {
  if(contextBlocked.value)return false;
  if(!mutations.dirty&&!creation.dirty)return true;
  if(leavePromise)return leavePromise;
  const owner=repository.value, edit=creation.view??mutations.view;
  leaveOwner=owner;
  let source:Element|null=document.activeElement;while(source?.shadowRoot?.activeElement)source=source.shadowRoot.activeElement;
  leaveReturn.value=source instanceof HTMLElement&&source.isConnected&&source.getClientRects().length?source:document.querySelector<HTMLElement>('acorn-panel[label="Mention type editor"] h2,[data-mention-create] h2');leaveOpen.value=true;
  leavePromise=new Promise<boolean>(resolve=>{leaveDecision=resolve;});
  const discard=await leavePromise;leavePromise=null;
  if(!discard||owner!==repository.value||edit!==(creation.view??mutations.view)||contextBlocked.value)return false;
  if(owner.mode==='sdk'&&intent!=='sign-out'){
    try{if((await owner.host(new AbortController().signal)).state!=='ready')return false;}catch{return false;}
    if(owner!==repository.value||edit!==(creation.view??mutations.view)||contextBlocked.value)return false;
  }
  return creation.view?creation.cancel():mutations.cancel();
}
watch(repository,()=>decideLeave(false));
function recheckAccess(){if(repository.value.mode==='sdk'&&host.value&&state.value!=='loading')void verifyHost();}
onMounted(()=>window.addEventListener('focus',recheckAccess));
onBeforeUnmount(()=>{window.removeEventListener('focus',recheckAccess);void decideLeave(false);});
defineExpose({ panelOpen, panelLabel, companion, closePanel, closeCreation, createReturnFocus: () => returnTarget, retryDetail: loadDetail, afterDetailClose, requiresLeaveGuard, contextBlocked, requestLeave });
const gate = computed(() => hostError.value || host.value?.state === 'verification-error' ? 'Couldn’t verify workspace.' : host.value?.state === 'target-selection' ? 'Choose a workspace before loading mention types.' : host.value?.state === 'provisioning' ? 'Preparing workspace…' : 'Checking workspace…');
function recoverFocus() {
  if (region.value?.contains(document.activeElement)) region.value.focus({ preventScroll: true });
}
function retryList() { recoverFocus(); void loadList(); }
function retryProviders() { recoverFocus(); void loadProviders(); }
function retryHost() { recoverFocus(); if(repository.value.mode==='sdk'&&requiresLeaveGuard.value)void verifyHost();else void loadHost(false, true); }
holdStartupWhile(() => (!host.value && !hostError.value) || (host.value?.state === "ready" && (state.value === "loading" || providerState.value === "loading")));
</script>

<template>
  <section ref="region" aria-label="Mention types collection" tabindex="-1"><AcornStack>
    <template v-if="host?.state !== 'ready' || hostError">
      <AcornHeading size="xl"><h2>Mentions</h2></AcornHeading>
      <LoadingStatus view v-if="!hostError && (!host || host.state === 'checking' || host.state === 'provisioning')" :message="gate" />
      <AcornText v-else size="sm" :role="hostError || host?.state === 'verification-error' ? 'alert' : 'status'"><p>{{ gate }}</p></AcornText>
      <AcornButton v-if="hostError || host?.state === 'verification-error'" variant="secondary" size="sm"><button type="button" @click="retryHost">Retry workspace verification</button></AcornButton>
    </template>
    <template v-else>
      <div v-if="providerState === 'error'" class="mention-provider-recovery">
        <AcornText size="sm" role="alert"><p>Couldn’t load mention providers. Provider names may be unavailable.</p></AcornText>
        <AcornButton variant="secondary" size="sm"><button type="button" @click="retryProviders">Retry mention providers</button></AcornButton>
      </div>
      <LoadingStatus v-else-if="providerState === 'loading' && state === 'ready'" message="Loading mention providers…" />
      <MentionTypesCollection ref="collection" :rows="rows" :providers="providers" :state="state" :query="query" :sort="sort" :availability="availability" :create-reason="creation.view ? 'Close the current creation before starting another.' : creation.reason" @create="startCreate" :active-id="panelOpen ? companion?.id : undefined" @query="query = $event" @sort="changeSort" @retry="retryList" @select="selectMention" />
    </template>
  </AcornStack></section>
  <Teleport to="body"><AcornConfirmationDialog :open="leaveOpen" :final-focus-element="leaveReturn" @confirmation-action="decideLeave($event.detail.action==='confirm')">
    <section data-acorn-confirmation-dialog-content>
      <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved mention changes</h2></AcornHeading></header>
      <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard unsaved mention changes?</p></AcornText></AcornBox></div>
      <footer class="mention-leave-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer>
    </section>
  </AcornConfirmationDialog></Teleport>
</template>

<style scoped>
.mention-provider-recovery { display: flex; flex-direction: column; align-items: flex-start; gap: var(--acorn-space-md); }
.mention-leave-actions { display:flex; flex-wrap:wrap; justify-content:end; gap:var(--acorn-space-sm); }
</style>
