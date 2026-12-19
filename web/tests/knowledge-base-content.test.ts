import assert from 'node:assert/strict';
import {test} from 'node:test';
import {knowledgeBaseContentExcerpt,knowledgeBaseContentRows,sortKnowledgeBaseContent} from '../src/lib/knowledge-base-content.ts';
import type { KnowledgeBaseContentPage } from "../src/lib/responses/knowledge-bases.ts";
test('flat content keeps user source-like fields as JSON data rather than inventing document identity',()=>{
 const data={filename:'user-field.txt',title:'User column',chunk_index:99,nested:{value:true}},page:KnowledgeBaseContentPage={chunks:[{id:'saved-row',content:JSON.stringify(data,null,2),source_file:'',chunk_index:0,char_count:0,word_count:0,score:null,score_kind:null,semantic_score:null,bm25_score:null,rrf_score:null,kb_id:null,document_id:null,citation_id:null,source:null,viewer_locator:null,metadata:{}}],page:1,page_size:20,total_pages:1,total_chunks:1,has_next:false,has_previous:false,filter:{source_file:null}};
 const result=knowledgeBaseContentRows(page);assert.equal(result.error,null);assert.deepEqual(result.rows,[{id:JSON.stringify(['saved-row',0]),source:'',chunk:1,content:JSON.stringify(data,null,2)}]);const text='x'.repeat(400);assert.equal(knowledgeBaseContentExcerpt(text).length,320);assert.equal(knowledgeBaseContentExcerpt(text).at(-1),'…');assert.equal(knowledgeBaseContentExcerpt('exact'),'exact');
});
test('content sorting is local and numeric, retains ties and leaves the original loaded page order intact',()=>{
 const rows=[{id:'a',source:'Same source',chunk:11,content:'Beta'},{id:'b',source:'Same source',chunk:2,content:'Alpha'},{id:'c',source:'Same source',chunk:2,content:'Gamma'}];assert.deepEqual(sortKnowledgeBaseContent(rows,{field:'chunk',direction:'asc'}).map(row=>row.id),['b','c','a']);assert.deepEqual(sortKnowledgeBaseContent(rows,{field:'source',direction:'desc'}).map(row=>row.id),['a','b','c']);assert.deepEqual(rows.map(row=>row.id),['a','b','c']);
});

test('native chunk metadata title remains a display label without changing document identity',()=>{
 const page={chunks:[{id:'saved',content:'Native content',chunk_index:0,source_file:'source.txt',metadata:{title:'Native title'}}]} as unknown as KnowledgeBaseContentPage;
 assert.equal(knowledgeBaseContentRows(page).rows[0]?.source,'Native title');assert.equal(knowledgeBaseContentRows(page).rows[0]?.id,JSON.stringify(['saved',0]));
});
