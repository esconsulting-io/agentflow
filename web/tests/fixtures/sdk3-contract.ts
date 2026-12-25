
import agentTemplate from './sdk3-agent-summary.json' with {type:'json'};
export const stamp='2026-11-08T00:00:00Z';
type Row=Record<string,unknown>;
const refs=(value:unknown)=>Array.isArray(value)?value.map(item=>typeof item==='string'?{id:item,name:item}:item):[];
export function agentWire(row:Row,config:Row={},parents:Row[]=[],detail=false){
 const merged={...agentTemplate,...Object.fromEntries(Object.keys(agentTemplate).filter(key=>key in row).map(key=>[key,row[key]])),agents:parents.map(item=>({id:item.id,name:item.name})),source:row.is_system===true||row.is_system_agent===true?'system':'custom',role:row.role??(row.name==='MainAgent'?'agent':'sub_agent'),can_be_chat_root:row.can_be_chat_root??row.name==='MainAgent',available:row.available??row.enabled??true,editable:row.editable??(row.is_system!==true&&row.is_system_agent!==true),...(detail?Object.fromEntries(Object.keys(agentTemplate).filter(key=>key in config).map(key=>[key,config[key]])):{}),llm_config:row.llm_config??(detail?config.llm_config??{}:{}),resolved_llm_config:{...agentTemplate.resolved_llm_config,...(row.resolved_llm_config as Row??{}),model:(row.llm_config as Row|undefined)?.model??(detail?(config.llm_config as Row|undefined)?.model:undefined)??(row.resolved_llm_config as Row|undefined)?.model??"model-ready"},id:row.id,name:detail?config.name??row.name:row.name,display_name:row.display_name??row.label??row.name,default_display_name:row.default_display_name??row.label??row.name,display_name_override:row.display_name_override??null};
 if(!detail)return merged;
 const fields={tenant_configurable_llm:true,additional_context:null,max_turns:10,keep_messages:10,revision:1,voice:'friendly',style:'balanced',verbosity:'high',reply_mode:'when_relevant',require_approval:false,animation_type:null};
 return {...merged,...fields,...Object.fromEntries(Object.keys(fields).filter(key=>key in config).map(key=>[key,config[key]]))};
}
const shared=(row:Row)=>({source:'custom',available:row.enabled??true,editable:true,default_for_new_agent:false,created_at:stamp,updated_at:stamp,...row,agents:refs(row.agents)});
export function toolWire(row:Row,assigned=false){
 const kind=row.kind??row.source??'custom';
 const value={...shared(row),display_name:row.display_name??row.name,description:row.description??'',group:null,tags:[],icon:null,icon_variant:null,icon_color:null,approval_timeout:null,revision:1,created_by_user_id:null,mcp_server_id:null,mcp_server_name:null,required_for:[],required_tools:[],required_skills:[],required_artifacts:[],available_during:[],integration_dependencies:[],integration_availability:null,locked_arguments:{},bound_arguments:{},lockable_arguments:[],parameters:{type:'object',properties:{}},parameter_type_hints:{},examples:[],animation_type:null,timeline_source:null,show_in_timeline:false,show_in_panel:true,runtime_visibility:'always',execution_timeout:null,auth:null,supports_async:false,client_dependencies:[],...row,available:row.enabled===false?false:row.available??true,approval_required:row.approval_required??false,kind,source:kind==='system'?'system':'custom',agents:refs(row.agents)};
 return assigned?{...value,assignment:{approval_required:row.approval_required??null,approval_timeout:null,execution_timeout:null,automatically_attached:false,required_by:[]}}:value;
}
export function skillWire(row:Row){return {...shared(row),tags:[],required_tools:[],required_skills:[],required_artifacts:[],managed:false,revision:1,owner_scope:null,files:[],body:'',frontmatter:{},...row,source:row.source??(row.origin==='system'?'system':'custom'),agents:refs(row.agents)};}
export function artifactTypeWire(row:Row){return {...shared(row),owner_scope:null,archived:false,label:row.name,actions:{},action_names:[],action_metadata:{},state_actions:{},event_actions:[],backend_actions:[],requires_review:false,review_resolves_on:[],auto_open:'never',summarizer_name:null,has_custom_renderer:false,render_spec:null,example_content:null,mdx_source:null,example_data:null,required_tools:[],required_skills:[],llm_authored:false,...row,description:row.description??'',display_mode:row.display_mode??'panel',source:row.origin==='system'?'system':row.source??'custom',inline_title:row.inline_title??'',icon:row.icon??'',default_status:row.default_status??'draft',in_progress_status:row.in_progress_status??'in_progress',supports_streaming:row.supports_streaming??false,stream_progress:row.stream_progress??false,stream_result:row.stream_result??false,body:row.body??'',agents:refs(row.agents)};}
export function knowledgeBaseWire(row:Row){return {...shared(row),description:null,tags:[],group:null,icon:null,icon_color:null,icon_variant:null,animation_type:null,source_type:null,source_paths:[],source_config:{},chunk_size:null,overlap_percentage:null,chunking_strategy:null,embedding_model:null,vector_db_type:null,enrichment_schema:null,enrichment_completed_at:null,contextual_model:null,contextual_mode:null,contextual_batch_size:null,context_max_chars:null,multi_vector_fields:[],default_title_alpha:null,default_field_alphas:{},reranker_model:null,reranker_top_n:null,query_processor_config:null,processing_status:null,processing_error:null,requires_refresh:false,refresh_required_settings:[],requires_reindex:false,searchable_index_fingerprint:null,searchable_index_version:null,index_state:'empty',file_count:0,chunk_count:0,document_count:0,is_public:false,created_by_user_id:null,owner_scope:null,scope_relation:'tenant',files_without_readable_content:[],...row,processing_stats:row.processing_stats??{total_characters:0,total_words:0,avg_chunk_size:0},agents:refs(row.agents)};}
export function guardrailWire(value:object){const row=value as Row;return {...shared(row),default_for_new_agent:row.default_for_new_agent??row.enabled??false,name:row.label??row.id,description:row.description??'',stage:'prompt',execution_mode:'blocking',evaluator_type:'llm',model:null,cadence:'every_turn',check_every_n_messages:1,on_violation:'replace',customized:false,can_delete:true,policy:null,default_policy:null,replacement_message:'',default_replacement_message:'',default_model:null,default_cadence:'every_turn',default_check_every_n_messages:1,default_on_violation:'replace',config:{},default_config:{},config_schema:{},available_models:[],...row};}
export function promptBlockWire(row:Row){return {category:"",ttl:null,...row,available:row.available??row.enabled??true,can_manage:row.can_manage??true,owner_scope:row.owner_scope??null};}
export function conversationWire(row:Row){return {creation_scope:{status:'unknown'},latest_run_status:null,owner_principal:null,...row};}
export function artifactWire(row:Row){return {resolved_review_marker_id:null,state:{},preview:null,created_at:stamp,updated_at:stamp,created_by_part_id:null,updated_by_part_id:null,...row,content_hash:row.content_hash??JSON.stringify(row.content)};}
function currentMcpFields(row:Row){const fields={...row};delete fields.allowed_credential_scopes;delete fields.default_credential_scope;return fields;}
export function mcpServerWire(row:Row){return {description:null,icon:null,tenant_context_header:null,oauth_issuer:null,oauth_client_id:null,oauth_scopes:null,has_oauth_client_secret:false,catalog_digest:null,last_discovered_at:null,catalog_tool_count:0,imported_tool_count:0,credentials:[],trust_read_only_hints:false,...row,available:row.available??row.status!=='disabled',oauth_resource:row.oauth_resource??null};}

export function sdk3Wire(value:unknown):unknown {
 if(Array.isArray(value))return value.map(sdk3Wire);
 if(!value||typeof value!=='object'||value instanceof Date)return value;
 const row=value as Row;const nested=Object.fromEntries(Object.entries(row).map(([key,item])=>[key,sdk3Wire(item)]));
 if(row.conversation&&typeof row.conversation==='object')return {created:true,...nested};
 if(row.artifact_type&&row.id&&row.content)return artifactWire(nested);
 if(row.id&&(row.agent_id||row.origin_type)&&!row.name&&!row.artifact_type)return conversationWire(nested);
 if(row.file_id&&row.original_name)return {can_delete:true,...nested};
 if(row.id&&row.endpoint_url&&'auth_type'in row)return mcpServerWire(currentMcpFields(nested));
 if(row.remote_tool_name)return {...nested,imported_available:row.imported_available??row.imported_enabled??false};
 if(row.catalog_id&&Array.isArray(row.source_urls))return currentMcpFields(nested);
 if(row.id&&'parameters'in row&&row.name)return toolWire(nested);
 if(row.id&&row.name&&Array.isArray(row.files)&&'body'in row)return skillWire(nested);
 if(row.id&&row.name&&'display_mode'in row)return artifactTypeWire(nested);
 return nested;
}
export function kbFileWire(row:Row){return {file_hash:null,s3_key:null,chunk_count:0,created_at:null,last_modified:null,size_bytes:null,size_mb:null,file_type:null,media_type:null,source_type:null,viewer_locator:null,...row,document_id:row.document_id??row.filepath??row.filename??'fixture-document',filename:row.filename??row.document_id??'',display_name:row.display_name??row.filename??'',filepath:row.filepath??'',processing_status:row.processing_status??'completed'};}
export function kbChunkWire(row:Row,index=0){return {source_file:'',chunk_index:index,char_count:String(row.content??'').length,word_count:0,score:null,score_kind:null,semantic_score:null,bm25_score:null,rrf_score:null,kb_id:null,document_id:null,citation_id:null,source:null,viewer_locator:null,...row,metadata:{...(typeof row.title==="string"?{title:row.title}:{}),...(row.metadata as Row??{})}};}
export function sdk3LabWire(value:unknown):unknown {
 if(Array.isArray(value))return value.map(sdk3LabWire);
 if(!value||typeof value!=='object')return value;
 const row=value as Row;
 const out=Object.fromEntries(Object.entries(row).map(([key,item])=>[key,sdk3LabWire(item)]));
 if(Array.isArray(row.lanes)&&typeof row.prompt==='string')out.responses=out.lanes;
 if(Array.isArray(row.candidates)&&Array.isArray(row.messages)&&typeof row.id==='string'){
  const lanes=Array.isArray(row.lanes)?row.lanes as Row[]:[];
  out.candidates=(row.candidates as Row[]).map(candidate=>({...candidate,conversation_id:candidate.conversation_id??lanes.find(lane=>lane.candidate_id===candidate.id)?.conversation_id}));
  out.messages=(row.messages as Row[]).map(message=>({...message,responses:message.responses??message.lanes??[]}));
  if(row.evaluation_source&&typeof row.evaluation_source==='object')out.evaluation_source={question_id:'fixture-question',turns:[],eval_environment:null,judge_model_id:'fixture-judge',judge_reasoning:{mode:'omitted'},judge_max_tokens:1000,runtime_overrides:{},verdict:null,...row.evaluation_source};
 }
 if(row.conversation&&typeof row.conversation==='object')out.conversation=conversationWire(row.conversation as Row);
 if(row.id&&typeof row.agent_id==='string'&&'origin_type'in row&&!row.name&&!row.artifact_type)return conversationWire(out);
 return out;
}
