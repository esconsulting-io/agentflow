import type { BrandProfile } from "./responses/settings.ts";
export const brandProfileFields=['company_name','overview','colors','color_blends','color_usage_rules','typography','hierarchy','social_links','company_links','hero_image_url','design_tokens'] as const;
export type BrandProfileField=typeof brandProfileFields[number];
export type BrandProfileValues=Pick<BrandProfile,BrandProfileField>;
export interface BrandProfileNode{kind:'text'|'color'|'integer'|'select'|'list'|'object';label:string;placeholder?:string;nullable?:boolean;optional?:boolean;multiline?:boolean;minLength?:number;maxLength?:number;pattern?:RegExp;http?:boolean;min?:number;max?:number;choices?:readonly string[];minItems?:number;maxItems?:number;item?:BrandProfileNode;fields?:Readonly<Record<string,BrandProfileNode>>;initial?:unknown}
const text=(label:string,maxLength:number,placeholder:string,extra:Partial<BrandProfileNode>={}):BrandProfileNode=>({kind:'text',label,maxLength,placeholder,...extra});
const choice=(label:string,choices:readonly string[],nullable=false):BrandProfileNode=>({kind:'select',label,choices,nullable});
const list=(label:string,maxItems:number,item:BrandProfileNode,minItems=0):BrandProfileNode=>({kind:'list',label,maxItems,minItems,item});
const object=(label:string,fields:Record<string,BrandProfileNode>):BrandProfileNode=>({kind:'object',label,fields});
const hex:BrandProfileNode={kind:'color',label:'Color',pattern:/^#[0-9a-f]{6}$/i,initial:'#000000'};
const url=(label:string,placeholder:string,nullable=false)=>text(label,2048,placeholder,{http:true,nullable,minLength:nullable?0:1});
const link=object('Link',{label:text('Label',80,'e.g. About us',{minLength:1}),url:url('URL','https://example.com/about')});
const casing=['normal','uppercase','lowercase'] as const;
// Exact Core 85c78deb BrandProfileBase and nested input constraints.
export const brandProfileSchema=object('Brand profile',{
 company_name:text('Company name',255,'e.g. Northwind Design',{nullable:true}),overview:text('Overview',8000,'Describe what your company does and who it serves.',{nullable:true,multiline:true}),
 colors:list('Colors',16,object('Color',{role:choice('Role',['key','base','accent']),name:text('Name',60,'e.g. Ocean blue',{minLength:1}),hex,description:text('Description',500,'e.g. Used for primary buttons.',{nullable:true,optional:true,multiline:true})})),
 color_blends:list('Color blends',4,object('Color blend',{name:text('Blend name',60,'e.g. Ocean blue',{minLength:1}),stops:list('Stops',6,object('Stop',{name:text('Name',60,'e.g. Ocean blue',{minLength:1}),hex}),2)})),
 color_usage_rules:list('Color usage rules',8,text('Usage rule',240,'e.g. Use blue for primary actions.',{minLength:1,pattern:/\S/})),
 typography:list('Fonts',4,object('Font',{role:choice('Role',['primary','label']),family:text('Font family',120,'e.g. Inter',{minLength:1}),weights:list('Weights',12,text('Weight',20,'e.g. 400',{minLength:1,pattern:/\S/,initial:'400'}),1),casing:{...choice('Casing',[...casing,'title'],true),optional:true}})),
 hierarchy:list('Text styles',8,object('Text style',{level:choice('Level',['h1','h2','h3','body','caption']),family:text('Font family',120,'e.g. Inter',{minLength:1}),weight:text('Weight',20,'e.g. 400',{minLength:1}),size_px:{kind:'integer',label:'Size (px)',min:1,max:400,nullable:true,optional:true},casing:{...choice('Casing',casing,true),optional:true}})),
 social_links:list('Social links',12,link),company_links:list('Company links',16,link),hero_image_url:url('Hero image URL','https://example.com/hero.jpg',true),
 design_tokens:object('Design tokens',{radius_px:{...list('Corner radii in pixels',8,{kind:'integer',label:'Radius',min:0,max:256}),optional:true},spacing_px:{...list('Spacing in pixels',12,{kind:'integer',label:'Spacing',min:0,max:256}),optional:true},website_images:{...list('Website images',16,link),optional:true},website_samples:{...list('Website references',16,text('Website sample',600,'Observed type, layout or imagery',{minLength:1})),optional:true},shadow_tokens:{...list('Shadow tokens',8,text('Shadow token',240,'e.g. 0 2px 8px rgba(0, 0, 0, 0.15)',{minLength:1})),optional:true}}),
});
export const brandProfileRecord=(value:unknown):value is Record<string,unknown>=>Boolean(value)&&typeof value==='object'&&!Array.isArray(value);
export function brandProfileDefault(node:BrandProfileNode):unknown{if(node.initial!==undefined)return structuredClone(node.initial);if(node.nullable)return null;if(node.kind==='list')return Array.from({length:node.minItems??0},()=>brandProfileDefault(node.item!));if(node.kind==='object')return Object.fromEntries(Object.entries(node.fields!).map(([key,child])=>[key,brandProfileDefault(child)]));if(node.kind==='select')return node.choices![0];return node.kind==='integer'?node.min??0:'';}
export function brandProfileNodeError(node:BrandProfileNode,value:unknown):string{
 if(value===undefined&&node.optional||value===null&&node.nullable)return'';
 if(node.kind==='object')return !brandProfileRecord(value)?'This group could not be verified.':Object.keys(value).some(key=>!Object.hasOwn(node.fields!,key))?'This group contains unsupported fields.':'';
 if(node.kind==='list')return !Array.isArray(value)?'This list could not be verified.':value.length<(node.minItems??0)?`Keep at least ${node.minItems} items.`:value.length>(node.maxItems??Infinity)?`Use at most ${node.maxItems} items.`:'';
 if(node.kind==='integer')return typeof value!=='number'||!Number.isSafeInteger(value)?'Enter a whole number.':value<(node.min??-Infinity)||value>(node.max??Infinity)?`Use a value from ${node.min} to ${node.max}.`:'';
 if(typeof value!=='string')return'Enter a value.';
 if(node.kind==='select')return node.choices!.includes(value)?'':'Choose a listed value.';
 if(value.length<(node.minLength??0))return'This value is required.';
 if(value.length>(node.maxLength??Infinity))return`Use at most ${node.maxLength} characters.`;
 if(node.pattern&&!node.pattern.test(value))return node.kind==='color'?'Use a six-digit #RRGGBB color.':'Enter a valid nonempty value.';
 if(node.http){try{const url=new URL(value.trim());if(!['http:','https:'].includes(url.protocol)||!url.hostname)return'Enter an absolute HTTP or HTTPS URL.';}catch{return'Enter an absolute HTTP or HTTPS URL.';}}
 return'';
}
export function brandProfileErrors(value:unknown,node=brandProfileSchema,path=node.label):string[]{const error=brandProfileNodeError(node,value);if(error)return[path+': '+error];if(value===null||value===undefined)return[];if(node.kind==='object')return Object.entries(node.fields!).flatMap(([key,child])=>brandProfileErrors((value as Record<string,unknown>)[key],child,path+' / '+child.label));if(node.kind==='list')return(value as unknown[]).flatMap((item,index)=>brandProfileErrors(item,node.item!,path+' '+(index+1)));return[];}
function normalize(node:BrandProfileNode,value:unknown):unknown{if(value===undefined&&node.optional)return brandProfileDefault(node);if(value===null||value===undefined)return value;if(node.kind==='object')return Object.fromEntries(Object.entries(node.fields!).map(([key,child])=>[key,normalize(child,(value as Record<string,unknown>)[key])]));if(node.kind==='list')return(value as unknown[]).map(item=>normalize(node.item!,item));return node.http&&typeof value==='string'?value.trim():value;}
export function parseBrandProfileValues(value:unknown):BrandProfileValues{if(!brandProfileRecord(value))throw Error('Invalid brand profile.');const picked=Object.fromEntries(brandProfileFields.map(key=>[key,value[key]]));const errors=brandProfileErrors(picked);if(errors.length)throw Error(errors[0]);return normalize(brandProfileSchema,picked) as BrandProfileValues;}
function canonical(value:unknown):unknown{if(Array.isArray(value))return value.map(canonical);return brandProfileRecord(value)?Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])])):value;}
export function sameBrandProfileValue(a:unknown,b:unknown){return JSON.stringify(canonical(a))===JSON.stringify(canonical(b));}
export function brandProfilePatch(before:BrandProfileValues,after:BrandProfileValues){return Object.fromEntries(brandProfileFields.filter(key=>!sameBrandProfileValue(before[key],after[key])).map(key=>[key,after[key]])) as Partial<BrandProfileValues>;}
