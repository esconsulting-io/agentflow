import {createApp} from 'vue';
import ChatWorkspace from '../../../src/components/chat/ChatWorkspace.vue';
import {createChatArtifactAuthoring} from '../../../src/lib/chat-artifact-authoring';
import type {ArtifactAuthoringHost,ArtifactAuthoringIntent,ArtifactDraftOccurrence} from '../../../src/lib/artifact-authoring';
import '@es-agentflow/acorn-ui-elements/styles.css';
import '../../../src/theme.css';
import '../../../src/styles.css';
import '../../../src/components/chat/chat.css';
const calls:string[]=[];let mode='success',releaseRead:(()=>void)|undefined;
const draft={kind:'a2mdx' as const,definition:'@surface generated catalog="basic"\n@root\n<Column id="root"><Text id="title">{{/title}}</Text><MetricTile id="metric" label="Evidence" value="0"/><Badge id="badge" tone="positive">Ready</Badge><Pill id="pill" tone="warning">Review</Pill><Table id="table" rows=\'[{"name":"Native table"}]\'/></Column>',example:'{"/title":"Generated title"}'};
const make=(id:string):ArtifactDraftOccurrence=>({artifactId:id,attemptId:'attempt',conversationId:'conversation',occurrenceId:id,revision:'r1',draft:id==='second'?{...draft,example:'{"/title":"Second draft"}'}:draft,content:{label:'Generated renderer'},savedType:null,finalized:false,canEdit:true,canSave:true});
const values=new Map([['first',make('first')],['second',make('second')]]);
const host:ArtifactAuthoringHost={
 async send(_intent,_conversation,message,publish){calls.push('send:'+message.id);publish({kind:'conversation',conversationId:'conversation'});publish({kind:'text',text:'The **artifact draft** is ready.\n<artifact-marker type="draft_artifact_renderer" id="first" stream_status="complete" />\n\nReview it before saving.\n<artifact-marker id="second" type="draft_artifact_renderer" stream_status="complete" />',complete:true});for(const occurrence of values.values())publish({kind:'occurrence',occurrence});return{conversationId:'conversation'};},
 async read(_intent,item){calls.push('read:'+item.artifactId);if(mode==='read-error')throw Error('Could not load this artifact draft.');if(mode==='read-held')await new Promise<void>(resolve=>{releaseRead=resolve;});return values.get(item.artifactId)!;},
 async save(_intent,item,value){calls.push('save:'+item.artifactId);if(mode==='rejected')return{status:'rejected',message:'Draft save rejected.'};if(mode==='conflict')return{status:'conflict',message:'The draft changed. Reload current values.'};const accepted={...item,draft:value,revision:'r2'};values.set(item.artifactId,accepted);return mode==='unknown'?{status:'unknown',message:'Check the saved draft to confirm the outcome.'}:{status:'saved',occurrence:accepted};},
 async discard(_intent,item){return {...item,discarded:true,finalized:true,canEdit:false,canSave:false};},async finalize(_intent,item){calls.push('finalize:'+item.artifactId);const accepted={...item,finalized:true,savedType:{id:'saved-type',name:'Generated renderer'}};values.set(item.artifactId,accepted);return{status:'saved',type:accepted.savedType,occurrence:accepted};},
 async assign(){calls.push('assign');return{status:'assigned'};},async record(){calls.push('record');},async returnToArtifacts(){calls.push('return');},
};
const controller=createChatArtifactAuthoring({currentContextKey:()=> 'scope',acceptLaunch:()=>true,navigateToChat(){}});
const intent={id:'seed-intent',contextKey:'scope',context:{provider:{provider_id:'test',label:'Test',levels:[]},path:null},tenantId:'test',preferredAgentId:'main-agent',origin:'/configuration/artifacts',seed:{label:'Seed title',description:'Seed description'},prompt:'Design a reusable artifact type. Name: Seed title\nDescription: Seed description'} as unknown as ArtifactAuthoringIntent;
await controller.bridge.launch(intent,host);
Object.assign(window,{authoringProbe:{calls,mode(value:string){mode=value;},releaseRead(){releaseRead?.();},controller}});
const view=createApp(ChatWorkspace,{artifactAuthoring:controller,replayEnabled:false,menuOpen:false}).mount('#app');
Object.assign(Reflect.get(window,'authoringProbe'),{focusHeading(){(view as unknown as {focusHeading():void}).focusHeading();}});
