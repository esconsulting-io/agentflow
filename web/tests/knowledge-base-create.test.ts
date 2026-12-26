import assert from'node:assert/strict';
import{test}from'node:test';
import{defaultKnowledgeBaseDraft,effectiveKnowledgeBaseOverlap,normalizeKnowledgeBaseWebsiteUrl,parseKnowledgeBaseJson,splitKnowledgeBasePatterns,validateKnowledgeBaseAdvanced,validateKnowledgeBaseCommon,validateKnowledgeBaseFiles,validateKnowledgeBaseWebsite}from'../src/lib/knowledge-base-create.ts';
test('website normalization preserves explicit schemes and recognizes bare hosts and ports',()=>{
 for(const[input,expected,valid]of[
  ['http://example.com/path','http://example.com/path',true],['https://example.com','https://example.com',true],[' example.com/docs ','https://example.com/docs',true],['example.com:8080/path','https://example.com:8080/path',true],['localhost:3000','https://localhost:3000',true],['[::1]:3000/path','https://[::1]:3000/path',true],['127.0.0.1/docs','https://127.0.0.1/docs',true],
  ['ftp://example.com','ftp://example.com',false],['javascript:alert(1)','javascript:alert(1)',false],['mailto:test@example.com','mailto:test@example.com',false],['//example.com','//example.com',false],['not-a-url','not-a-url',false],['https://','https://',false],['','',false],
 ]as const){assert.equal(normalizeKnowledgeBaseWebsiteUrl(input),expected,input);const errors=validateKnowledgeBaseWebsite({...defaultKnowledgeBaseDraft(),source:'website',websiteUrl:input});assert.equal(!errors.websiteUrl,valid,input);}
});
test('website optional limits accept advertised endpoints and reject outside, nonfinite and fractional counts',()=>{
 const draft={...defaultKnowledgeBaseDraft(),source:'website' as const,websiteUrl:'https://example.com'};
 for(const[key,valid,invalid]of[
  ['maxDepth',['','1','10'],['0','11','1.5','NaN','Infinity']],['maxPages',['','1','100'],['0','101','2.5','NaN','Infinity']],['crawlDelay',['','0.5','10','2.5'],['0.1','10.5','0.7','NaN','Infinity']],
 ]as const){for(const value of valid)assert.equal(validateKnowledgeBaseWebsite({...draft,[key]:value})[key],undefined,`${key}=${value}`);for(const value of invalid)assert.ok(validateKnowledgeBaseWebsite({...draft,[key]:value})[key],`${key}=${value}`);}
});
test('pattern parsing keeps raw draft work separate from normalized nonblank values',()=>{const raw=' docs/*,\n guides/*,,\n ';assert.deepEqual(splitKnowledgeBasePatterns(raw),['docs/*','guides/*']);assert.equal(raw,' docs/*,\n guides/*,,\n ');});
test('common validation rejects blank names and missing active-source files without modifying input',()=>{const draft=defaultKnowledgeBaseDraft();draft.name='   ';assert.deepEqual(validateKnowledgeBaseCommon(draft,[]),{name:'Name is required',files:'At least one file is required'});assert.equal(draft.name,'   ');});
test('chooser format policy is case insensitive and rejects unknown extensions without inventing byte limits',()=>{assert.equal(validateKnowledgeBaseFiles([new File(['x'],'GUIDE.PDF'),new File(['x'],'notes.md')]),null);assert.match(validateKnowledgeBaseFiles([new File(['x'],'program.exe')])!,/Unsupported file type/);});
test('a new creation draft has independent retained source and advanced state',()=>{const a=defaultKnowledgeBaseDraft(),b=defaultKnowledgeBaseDraft();a.multiVectorFields.push('title');a.fieldAlphas.title='0.5';assert.deepEqual(b.multiVectorFields,[]);assert.deepEqual(b.fieldAlphas,{});assert.equal(b.chunkSize,'1200');assert.equal(b.chunkOverlap,'180');});
test('ingestion validates optional and coupled boundaries and exposes the effective rounded overlap',()=>{
 const draft=defaultKnowledgeBaseDraft();
 for(const size of['','200','4000'])assert.equal(validateKnowledgeBaseAdvanced({...draft,chunkSize:size,chunkOverlap:''}).chunkSize,undefined);
 for(const size of['199','4001','200.5','Infinity','NaN'])assert.ok(validateKnowledgeBaseAdvanced({...draft,chunkSize:size}).chunkSize);
 for(const overlap of['','0','100'])assert.equal(validateKnowledgeBaseAdvanced({...draft,chunkSize:'200',chunkOverlap:overlap}).chunkOverlap,undefined);
 for(const overlap of['-1','101','10.5','NaN','Infinity'])assert.ok(validateKnowledgeBaseAdvanced({...draft,chunkSize:'200',chunkOverlap:overlap}).chunkOverlap);
 assert.deepEqual(effectiveKnowledgeBaseOverlap(draft),{percentage:.15,characters:180,changed:false});assert.equal(effectiveKnowledgeBaseOverlap({...draft,chunkOverlap:'0'})?.percentage,.05);assert.equal(effectiveKnowledgeBaseOverlap({...draft,chunkOverlap:'600'})?.percentage,.25);assert.equal(effectiveKnowledgeBaseOverlap({...draft,chunkSize:''}),null);
 assert.equal(effectiveKnowledgeBaseOverlap({...draft,chunkOverlap:'181'})?.percentage,.1508);
});
test('both JSON settings require objects independently of enrichment and preserve omission versus empty object',()=>{
 for(const autoLabels of[false,true])for(const key of['enrichmentSchema','metadata']as const){for(const raw of['','{}','{"x":1}'])assert.equal(validateKnowledgeBaseAdvanced({...defaultKnowledgeBaseDraft(),autoLabels,[key]:raw})[key],undefined);for(const raw of['[]','"text"','1','true','null'])assert.match(validateKnowledgeBaseAdvanced({...defaultKnowledgeBaseDraft(),autoLabels,[key]:raw})[key]!,/must be a JSON object/);assert.match(validateKnowledgeBaseAdvanced({...defaultKnowledgeBaseDraft(),autoLabels,[key]:'{broken'})[key]!,/valid JSON/);}
 assert.equal(parseKnowledgeBaseJson(''),undefined);assert.deepEqual(parseKnowledgeBaseJson('{}'),{});assert.throws(()=>parseKnowledgeBaseJson('[]'));
});
test('multi-vector validation distinguishes retained disabled fields and every active weight boundary',()=>{
 const draft={...defaultKnowledgeBaseDraft(),multiVector:true,multiVectorFields:['title']};
 assert.equal(validateKnowledgeBaseAdvanced({...draft,multiVectorFields:[]}).multiVectorFields,'Select at least one multi-vector field');
 for(const field of['title','section_title','summary','description']){for(const raw of['','0','1','.35'])assert.equal(validateKnowledgeBaseAdvanced({...draft,fieldAlphas:{[field]:raw}})[`alpha:${field}`],undefined);for(const raw of['-.1','1.1','NaN','Infinity']){assert.ok(validateKnowledgeBaseAdvanced({...draft,fieldAlphas:{[field]:raw}})[`alpha:${field}`]);assert.equal(validateKnowledgeBaseAdvanced({...draft,multiVector:false,fieldAlphas:{[field]:raw}})[`alpha:${field}`],undefined);}}
});

import {applySuggestions,settingsPreview} from '../src/lib/knowledge-base-suggestions.ts';
test('AI drafts editable fields without changing private access, models or manual indexing',()=>{
 const original={...defaultKnowledgeBaseDraft(),name:'User title',imageTextModel:'chosen',embeddingModel:'embed',tags:'existing'};
 const suggestion=settingsPreview.parse({suggestions:{settings:{
   name:'Guide',description:'Panel installation',group:'Solar',tags:['panels'],icon:'article',icon_color:'green',
   chunking_strategy:'markdown',chunk_size:800,overlap_percent:10,
 }}}).suggestions.settings;
 assert.deepEqual(applySuggestions(original,suggestion),{...original,description:'Panel installation',group:'Solar',icon:'article',iconColor:'green',chunkSize:'800',chunkOverlap:'80',chunkStrategy:'markdown'});
 const manual={...original,chunkSize:'900'};
 const applied=applySuggestions(manual,suggestion);
 assert.deepEqual([applied.chunkSize,applied.chunkOverlap,applied.chunkStrategy],['900','180','']);
 assert.throws(()=>settingsPreview.parse({suggestions:{settings:{...suggestion,visibility:'public'}}}));
});
