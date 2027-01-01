import type {ArtifactResponse} from '@es-agentflow/sdk';
export interface ToolDraftForm{name:string;description:string;code:string;schema:string;tags:string;group:string;approval:boolean;exportName:string}
const string=(value:unknown)=>typeof value==='string'?value:'';
export function toolDraftForm(artifact:Pick<ArtifactResponse,'content'>):ToolDraftForm{
 const content=artifact.content as Record<string,unknown>;
 return{name:string(content.name),description:string(content.description),code:string(content.function_code),schema:JSON.stringify(content.args_schema??{},null,2),tags:Array.isArray(content.tags)?content.tags.join(', '):string(content.tags),group:string(content.group),approval:content.require_approval===true,exportName:string(content.export_name)||string(content.name)};
}
