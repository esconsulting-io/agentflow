<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import DrawerRegion from "../DrawerRegion.vue";
import { drawerWidth } from "../../lib/drawer-widths";
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import {agentContextShell,wikiNavigationPage,type WorkspacePage} from "../../lib/workspace-navigation";
import WorkspaceSectionLayout from "../WorkspaceSectionLayout.vue";
import LoadingStatus from "../LoadingStatus.vue";
import CollectionLoadingAnnouncement from "../tables/CollectionLoadingAnnouncement.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornFormField,AcornInformationList,AcornInput,AcornMainContent,AcornMarkdown,AcornMarkdownEditor,AcornPanel,AcornSplitLayout,AcornStack,AcornTable} from '@es-agentflow/acorn-ui-vue';
import type {MarkdownEditorInputDetail} from '@es-agentflow/acorn-ui-elements';
import {AcornHeading,AcornText} from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import CreateWorkspace from '../CreateWorkspace.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import {createWikiEditor,WikiSessionChangedError,type WikiRepository,type WikiRow} from '../../lib/wiki';

const props=defineProps<{repository:WikiRepository;search:string;menuOpen:boolean;pages:readonly WorkspacePage[];link:(path:string)=>string}>();
const emit=defineEmits<{navigate:[path:string,replace:boolean];'open-navigation':[button:HTMLButtonElement]}>();
const revision=ref(0),editor=createWikiEditor(props.repository,()=>revision.value++);
const state=computed(()=>{void revision.value;return{...editor.state,baseline:editor.state.baseline?{...editor.state.baseline}:null,draft:{...editor.state.draft}};});
const busy=computed(()=>{void revision.value;return editor.busy;}),unresolved=computed(()=>{void revision.value;return editor.unresolved;});
const dirty=computed(()=>{void revision.value;return editor.dirty;});
const parameters=computed(()=>new URLSearchParams(props.search)),selected=computed(()=>parameters.value.get('wikiPage')),creating=computed(()=>parameters.value.get('wikiNew')==='1');
const query=computed(()=>parameters.value.get('wikiQuery')??''),searchDraft=ref(query.value);
const rows=shallowRef<WikiRow[]>([]),nextCursor=ref<string|null>(null),catalogState=ref<'loading'|'ready'|'error'|'retired'>('loading'),loadingMore=ref(false),catalogMessage=ref(''),lastLoadMore=ref(false);
const heading=ref<HTMLElement|null>(null),detailHeading=ref<HTMLElement|null>(null),primary=ref<HTMLElement|null>(null),split=ref<InstanceType<typeof AcornSplitLayout>|null>(null);
const createWorkspace=ref<InstanceType<typeof CreateWorkspace>|null>(null),newPage=ref<HTMLButtonElement|null>(null),editPage=ref<HTMLButtonElement|null>(null);
const compact=ref(false),narrow=ref(false),lastLink=shallowRef<HTMLElement|null>(null);
const primarySize = ref<number | null>(null);
const splitBounds = { primaryMin: 560, companionMin: 320 };
const panelOpen=computed(()=>Boolean(selected.value&&!creating.value)),view=computed(()=>panelOpen.value?(compact.value?'companion':'split'):'primary');
let alive=true,request:AbortController|null=null,searchTimer:ReturnType<typeof setTimeout>|undefined;
const cursors=new Set<string>();
const dialog=ref<'leave'|'signout'|'delete'|null>(null);let decide:((accepted:boolean)=>void)|undefined;
const pendingDelete = shallowRef<{ path: string; updated_at: string } | null>(null);
const confirmationSource = shallowRef<HTMLElement | null>(null);
const wikiDateFormatter = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
function url(updates:Record<string,string|null>={}){const next=new URLSearchParams(props.search);for(const[key,value]of Object.entries(updates)){if(value===null||value==='')next.delete(key);else next.set(key,value);}return`/context/wiki${next.size?'?'+next:''}`;}
function date(value:string|null){if(!value)return'—';const parsed=new Date(/T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(value)?value+'Z':value);return Number.isFinite(parsed.getTime())?wikiDateFormatter.format(parsed):'—';}
async function load(more=false,silent=false){
 if(!alive||catalogState.value==='retired')return;
 request?.abort();const operation=request=new AbortController(),owner=props.repository,cursor=more?nextCursor.value:null,search=query.value;
 lastLoadMore.value=more;
 if(more){loadingMore.value=true;}else if(!silent||!rows.value.length){rows.value=[];nextCursor.value=null;cursors.clear();catalogState.value='loading';}
 catalogMessage.value='';
 try{const page=await owner.list(search,cursor,operation.signal);if(!alive||request!==operation||operation.signal.aborted||props.repository!==owner)return;if(!more)cursors.clear();if(page.nextCursor&&cursors.has(page.nextCursor))throw Error('Wiki pagination did not advance.');if(more&&!search.trim()&&page.entries.some(item=>rows.value.some(previous=>previous.path===item.path)))throw Error('Wiki pagination repeated a page.');if(cursor)cursors.add(cursor);rows.value=more?[...rows.value,...page.entries]:page.entries;nextCursor.value=page.nextCursor;catalogState.value='ready';}
 catch(error){if(!alive||request!==operation||operation.signal.aborted)return;if(error instanceof WikiSessionChangedError){rows.value=[];nextCursor.value=null;catalogState.value='retired';editor.retire(error);catalogMessage.value=error.message;}else{catalogState.value='error';catalogMessage.value=more?'Couldn’t load more pages. The earlier results remain available.':'Couldn’t load Wiki pages. Try again.';}}
 finally{if(request===operation)loadingMore.value=false;}
}
function ask(kind:'leave'|'signout'|'delete', source?: HTMLElement){
 if(decide)return Promise.resolve(false);
 let active=document.activeElement;
 while(!source&&active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;
 confirmationSource.value=source??(active instanceof HTMLElement?active:null);
 dialog.value=kind;
 return new Promise<boolean>(resolve=>decide=resolve);
}
function resolveDialog(accepted:boolean){dialog.value=null;decide?.(accepted);decide=undefined;}
async function requestWorkspaceLeave(action:()=>void|Promise<void>,signOut=false){
 if(signOut){if(editor.requiresLeaveGuard&&!await ask('signout'))return false;clearTimeout(searchTimer);request?.abort();rows.value=[];editor.retire();await action();return true;}
 if(editor.unresolved){editor.state.message='Check the saved page before leaving this workspace.';revision.value++;return false;}
 if(editor.state.phase==='saving'||editor.state.checking)return false;
 if(editor.dirty){if(!await ask('leave'))return false;editor.discard();}
 await action();return true;
}
function navigate(event:MouseEvent,path:string){if(event.defaultPrevented||event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;event.preventDefault();void requestWorkspaceLeave(()=>emit('navigate',path,false));}
function open(event:MouseEvent,path:string){lastLink.value=event.currentTarget as HTMLElement;navigate(event,url({wikiPage:path,wikiNew:null}));}
async function close(){const path=state.value.draft.path,wasCreating=creating.value;await requestWorkspaceLeave(async()=>{editor.clear();emit('navigate',url({wikiPage:null,wikiNew:null}),false);await nextTick();const row=[...primary.value?.querySelectorAll<HTMLElement>('[data-wiki-path]')??[]].find(item=>item.dataset.wikiPath===path);const target=wasCreating?newPage.value:lastLink.value?.isConnected?lastLink.value:row?.matches('a')?row:row?.querySelector<HTMLElement>('a');(target??heading.value)?.focus({preventScroll:true});});}
function create(){void requestWorkspaceLeave(()=>emit('navigate',url({wikiNew:'1',wikiPage:null}),false));}
function search(event:Event){searchDraft.value=(event.target as HTMLInputElement).value;clearTimeout(searchTimer);searchTimer=setTimeout(()=>emit('navigate',url({wikiQuery:searchDraft.value.trim()||null}),true),250);}
async function afterSave(){if(!alive)return;if(editor.state.phase==='view'&&editor.state.baseline){if(creating.value)emit('navigate',url({wikiPage:editor.state.baseline.path,wikiNew:null}),true);void load(false,true);await nextTick();if(document.activeElement===document.body)detailHeading.value?.focus({preventScroll:true});}}
async function save(){await editor.save();await afterSave();}
async function doneEditing(){if(state.value.phase!=='edit'||dirty.value||busy.value||unresolved.value)return;editor.discard(false);await nextTick();editPage.value?.focus({preventScroll:true});}
async function useEdits(){await editor.useEdits();await afterSave();}
async function reloadSavedPage(){await editor.open(state.value.draft.path);await afterSave();}
async function check(){await editor.check();if(!alive)return;if(editor.state.phase==='idle'){emit('navigate',url({wikiPage:null,wikiNew:null}),true);void load(false,true);}else if(editor.state.phase==='view'){if(creating.value&&editor.state.baseline)emit('navigate',url({wikiPage:editor.state.baseline.path,wikiNew:null}),true);void load(false,true);}}
async function remove(source: HTMLButtonElement) {
 const view = state.value;
 const target = view.baseline;
 if (dialog.value || view.phase !== 'view' || !target || selected.value !== target.path) return;
 pendingDelete.value = target;
 const accepted = await ask('delete', source);
 pendingDelete.value = null;
 const current = editor.state.baseline;
 if (!accepted || !alive || selected.value !== target.path || editor.state.phase !== 'view' ||
  current?.path !== target.path || current.updated_at !== target.updated_at) return;
 await editor.remove();
 if (alive && selected.value === target.path && state.value.phase === 'idle') {
  emit('navigate',url({wikiPage:null,wikiNew:null}),true);
  void load(false,true);
 }
}
async function focusHeading(){await nextTick();if(creating.value)createWorkspace.value?.focusHeading();else (panelOpen.value?detailHeading.value:heading.value)?.focus({preventScroll:true});}
watch(query,()=>{searchDraft.value=query.value;void load();},{immediate:true});
watch([selected,creating],async([path,fresh])=>{if(dialog.value==='delete')resolveDialog(false);if(fresh){editor.create();void focusHeading();return;}if(path&&editor.state.baseline?.path!==path)await editor.open(path);else if(!path)editor.clear();if(alive&&panelOpen.value&&selected.value===path&&!creating.value){const active=document.activeElement;if(active===document.body||active===lastLink.value||active===split.value?.element||detailHeading.value?.closest('acorn-panel')?.contains(active))void focusHeading();}},{immediate:true});
watch(()=>state.value.phase,async(phase,previous)=>{if(phase==='retired'){rows.value=[];nextCursor.value=null;catalogState.value='retired';}else if(phase==='edit'&&previous==='view'){await nextTick();if(document.activeElement===document.body)detailHeading.value?.focus({preventScroll:true});}});
watch(() => split.value?.element, (element, _, cleanup) => {
 if (!element) return;
 const measure = () => {
  const width = element.clientWidth;
  compact.value = width < splitBounds.primaryMin + splitBounds.companionMin + 20;
  primarySize.value = Math.max(splitBounds.primaryMin, width - drawerWidth(element, 'md') - 1);
 };
 measure();
 const observer = new ResizeObserver(measure);
 observer.observe(element);
 cleanup(() => observer.disconnect());
}, { flush: 'post' });
watch(primary,(element,_previous,onCleanup)=>{if(!element)return;const measure=()=>narrow.value=element.getBoundingClientRect().width<960;measure();const observer=new ResizeObserver(measure);observer.observe(element);onCleanup(()=>observer.disconnect());},{flush:'post'});
onBeforeUnmount(()=>{alive=false;request?.abort();clearTimeout(searchTimer);editor.retire();resolveDialog(false);});
defineExpose({requestWorkspaceLeave,requiresLeaveGuard:computed(()=>{void revision.value;return editor.requiresLeaveGuard;}),contextBlocked:computed(()=>state.value.phase==='saving'||state.value.checking||unresolved.value),focusHeading,headingId:computed(()=>creating.value?'wiki-create-heading':panelOpen.value?'wiki-detail-heading':'wiki-heading')});
holdStartupWhile(() => catalogState.value === "loading" || state.value.phase === "loading");
</script>

<template>
 <AcornSplitLayout v-show="!creating" ref="split" :view="view" :bounds="splitBounds" :primary-size="panelOpen ? primarySize : null"
   :resizable="false" primary-label="Wiki pages" companion-label="Wiki page" @split-dismiss-request="close">
  <template #primary><main ref="primary" class="wiki-workspace" aria-labelledby="wiki-heading">
   <WorkspaceSectionLayout :shell="agentContextShell" :view="wikiNavigationPage" :active-page="wikiNavigationPage.id"
      :navigation-pages="pages" :link="link" :compact="narrow" :menu-open="menuOpen"
      @navigate="(event, path) => navigate(event, link(path))" @open-navigation="$emit('open-navigation', $event)">
    <template #main-content><AcornMainContent variant="constrained"><AcornStack role="group" aria-labelledby="wiki-heading">
     <div class="wiki-page-header"><AcornHeading size="xl"><h1 id="wiki-heading" ref="heading" tabindex="-1">Wiki</h1></AcornHeading><AcornButton variant="primary" size="sm"><button ref="newPage" type="button" :disabled="busy||unresolved||catalogState==='retired'" @click="create">New page</button></AcornButton></div>
     <AcornText size="sm" tone="secondary"><p>Pages are private to you.</p></AcornText>
     <AcornInput size="sm"><AcornFormField label="Search Wiki"><input type="text" role="searchbox" :value="searchDraft" :disabled="catalogState==='retired'" autocomplete="off" @input="search" /></AcornFormField></AcornInput>
     <AcornText v-if="catalogMessage" role="alert"><p>{{catalogMessage}}</p></AcornText>
     <AcornButton v-if="catalogState==='error'" variant="secondary" size="sm"><button type="button" @click="load(lastLoadMore)">Retry loading pages</button></AcornButton>
     <AcornText v-if="catalogState==='ready'&&!rows.length"><p>{{query?'No matching Wiki pages.':'No Wiki pages yet.'}}</p></AcornText>
     <AcornTable v-if="rows.length||catalogState==='loading'" identity-size="compact">
      <table v-responsive-columns="tableColumns.wiki" aria-label="Wiki pages" :aria-busy="catalogState==='loading'">
       <thead><tr><th scope="col">Page</th><th scope="col">Updated</th></tr></thead>
       <tbody>
        <tr v-if="catalogState==='loading'"><td colspan="2"><CollectionLoadingState decorative message="Loading Wiki pages…" /></td></tr>
        <tr v-for="row in rows" :key="row.key" :data-selected="selected===row.path||undefined">
         <th scope="row">
          <TableRecordIdentity :name="row.path" icon="page.wiki" :href="url({wikiPage:row.path,wikiNew:null})"
           data-acorn-table-row-highlight :data-wiki-path="row.path" :aria-current="selected===row.path?'page':undefined" @activate="open($event,row.path)" />
          <AcornText v-if="row.snippet" tone="secondary"><p>{{row.snippet}}</p></AcornText>
         </th>
         <td><time v-if="row.updated_at" :datetime="row.updated_at">{{date(row.updated_at)}}</time><span v-else>—</span></td>
        </tr>
       </tbody>
      </table>
     </AcornTable>
     <CollectionLoadingAnnouncement :loading="catalogState==='loading'" message="Loading Wiki pages…" />
     <AcornButton v-if="nextCursor" variant="secondary" size="sm" :loading="loadingMore"><button type="button" :disabled="loadingMore" @click="load(true)">Load more pages</button></AcornButton>
    </AcornStack></AcornMainContent></template>
   </WorkspaceSectionLayout>
  </main></template>
  <template #companion><AcornPanel body-scroll="content" v-if="panelOpen" label="Wiki page" dismiss-action="close" dismiss-label="Close Wiki page" @panel-dismiss-request="close">
   <div slot="header" class="wiki-heading"><AcornButton v-if="compact" variant="ghost" size="sm"><button type="button" aria-label="Open navigation" :aria-expanded="menuOpen" @click="$emit('open-navigation',$event.currentTarget as HTMLButtonElement)"><AppIcon name="navigation.menu" data-acorn-button-icon="start" /></button></AcornButton><AcornHeading size="sm"><h2 id="wiki-detail-heading" ref="detailHeading" tabindex="-1">{{creating?'New Wiki page':state.draft.path||'Wiki page'}}</h2></AcornHeading>
   </div>
   <DrawerDeleteMenu v-if="state.phase==='view'&&state.baseline" slot="actions" label="Delete page" @select="remove" />
   <AcornButton v-if="state.phase==='view'&&state.baseline" slot="actions" variant="secondary" size="sm"><button ref="editPage" type="button" @click="editor.edit()"><AppIcon name="action.edit" data-acorn-button-icon="start" />Edit page</button></AcornButton>
   <AcornButton v-else-if="state.phase==='edit'&&state.baseline&&!dirty&&!busy&&!unresolved" slot="actions" variant="secondary" size="sm"><button type="button" @click="doneEditing">Done editing</button></AcornButton>
   <DrawerSaveViewport>
   <DrawerRegion><AcornStack>
    <LoadingStatus v-if="state.phase==='loading'" message="Loading Wiki page…" />
    <AcornText v-if="state.message" :role="['edit','error','retired','conflict','uncertain'].includes(state.phase)?'alert':'status'"><p>{{state.message}}</p></AcornText>
    <AcornButton v-if="state.phase==='error'&&selected" variant="secondary"><button type="button" @click="editor.open(selected)">Retry loading page</button></AcornButton>
    <LoadingStatus v-if="state.phase==='saving'" message="Saving Wiki change…" />
    <template v-if="state.phase==='view'&&state.baseline"><AcornInformationList><dl><div><dt>Updated</dt><dd><time :datetime="state.baseline.updated_at">{{date(state.baseline.updated_at)}}</time></dd></div></dl></AcornInformationList><AcornMarkdown :content="state.baseline.content" :heading-level="3" /></template>
    <template v-if="['edit','saving','uncertain','conflict'].includes(state.phase)">
     <AcornMarkdownEditor :value="state.draft.content" source-label="Page content (required)" :rows="12" :disabled="busy||unresolved" @markdown-editor-input="editor.change('content',($event as CustomEvent<MarkdownEditorInputDetail>).detail.value)" />
    </template>
    <AcornButton v-if="state.phase==='uncertain'" variant="secondary"><button type="button" :disabled="state.checking" @click="check">Check saved state</button></AcornButton>
    <AcornStack v-if="state.phase==='conflict'"><AcornHeading size="sm"><h3>Current saved page</h3></AcornHeading><AcornMarkdown v-if="state.baseline" :content="state.baseline.content" :heading-level="4" /><AcornButton variant="secondary"><button type="button" @click="editor.open(state.draft.path)">Reload saved page</button></AcornButton><AcornButton v-if="state.baseline" variant="primary"><button type="button" @click="useEdits">Use my edits</button></AcornButton></AcornStack>
   </AcornStack></DrawerRegion>
    <template #save-bar>
      <UnsavedChangesFooter v-if="!creating && state.baseline" placement="drawer"
     :visible="dirty" :busy="state.phase==='saving'" :disabled="busy || unresolved || state.phase!=='edit' || !state.draft.content.trim()"
     :clear-disabled="busy || unresolved" :return-focus="detailHeading" save-label="Save page"
     :save-reason="unresolved ? 'Check the saved page before saving.' : !state.draft.content.trim() ? 'Enter page content.' : undefined"
     @clear="editor.discard(true)" @save="save" />
    </template>
  </DrawerSaveViewport>
  </AcornPanel></template>
 </AcornSplitLayout>
 <CreateWorkspace v-if="creating" ref="createWorkspace" title="New Wiki page" heading-id="wiki-create-heading"
   dismiss-label="Close Wiki page" @close="close">
   <AcornText v-if="state.message" :role="['edit','error','retired','conflict','uncertain'].includes(state.phase)?'alert':'status'"><p>{{state.message}}</p></AcornText>
   <LoadingStatus v-if="state.phase==='loading'" message="Loading Wiki page…" />
   <LoadingStatus v-if="state.phase==='saving'" message="Saving Wiki change…" />
   <template v-if="['edit','saving','uncertain','conflict'].includes(state.phase)">
     <AcornInput><AcornFormField label="Page path (required)"><input type="text" :value="state.draft.path" required
       :disabled="busy||unresolved||Boolean(state.baseline)" placeholder="team/notes.md" autocomplete="off"
       @input="editor.change('path',($event.target as HTMLInputElement).value)" /></AcornFormField></AcornInput>
     <AcornMarkdownEditor :value="state.draft.content" source-label="Page content (required)" :rows="12" :disabled="busy||unresolved"
       @markdown-editor-input="editor.change('content',($event as CustomEvent<MarkdownEditorInputDetail>).detail.value)" />
   </template>
   <AcornButton v-if="state.phase==='error'" variant="secondary">
     <button type="button" @click="reloadSavedPage">Retry loading page</button>
   </AcornButton>
   <AcornButton v-if="state.phase==='uncertain'" variant="secondary"><button type="button" :disabled="state.checking" @click="check">Check saved state</button></AcornButton>
   <AcornStack v-if="state.phase==='conflict'">
     <AcornHeading size="lg"><h2>Current saved page</h2></AcornHeading>
     <AcornMarkdown v-if="state.baseline" :content="state.baseline.content" :heading-level="3" />
     <AcornButton variant="secondary"><button type="button" @click="reloadSavedPage">Reload saved page</button></AcornButton>
     <AcornButton v-if="state.baseline" variant="primary"><button type="button" @click="useEdits">Use my edits</button></AcornButton>
   </AcornStack>
   <template #actions><div v-if="state.phase==='edit'" slot="footer">
     <AcornButton variant="primary"><button type="button" :disabled="!state.draft.path.trim()||!state.draft.content.trim()" @click="save">Save page</button></AcornButton>
   </div></template>
 </CreateWorkspace>
 <Teleport to="body"><AcornConfirmationDialog :open="dialog!==null" :final-focus-element="confirmationSource" @confirmation-action="resolveDialog($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{dialog==='delete'?'Delete Wiki page':dialog==='signout'?'Sign out':'Unsaved Wiki changes'}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{dialog==='delete'?`Delete ${pendingDelete?.path ?? 'this Wiki page'}? You can’t recover it after deletion.`:dialog==='signout'?'Unsaved edits will be discarded. A change already sent may still finish; check your Wiki pages when you return.':'Discard your unsaved Wiki edits before leaving?'}}</p></AcornText></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>{{dialog==='delete'?'Keep page':dialog==='signout'?'Stay signed in':'Keep editing'}}</button></AcornButton><AcornButton :variant="dialog==='signout'?'primary':'destructive'"><button type="button" data-acorn-confirmation-dialog-confirm>{{dialog==='delete'?'Delete page':dialog==='signout'?'Sign out':'Discard edits'}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>

<style scoped>
.wiki-workspace { height:100%; min-width:0; }
.wiki-heading { display:flex; align-items:center; gap:var(--acorn-space-sm); }
.wiki-page-header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:var(--acorn-space-sm); }
</style>
