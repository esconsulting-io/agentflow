import requests, tempfile, time, os, json
BASE='http://localhost:8000'

def create_kb(name, texts):
    files=[]; temps=[]
    for i,t in enumerate(texts):
        f=tempfile.NamedTemporaryFile('w', suffix=f'_{i}.txt', delete=False); f.write(t); f.close(); temps.append(f.name)
        files.append(('files',(f'doc_{i}.txt', open(f.name,'rb'),'text/plain')))
    r = requests.post(f"{BASE}/api/knowledge-bases/create-from-files", files=files, data={
        'name': name, 'description': 'validation', 'vector_db_type':'pgvector',
        'chunk_size':'250','chunk_overlap':'30','enable_llm_enrichment':'false','enable_contextual_retrieval':'false'
    }, timeout=180)
    for _,fh,_ in files: fh.close()
    for p in temps:
        try: os.remove(p)
        except: pass
    if r.status_code!=201: raise SystemExit(f"Create failed: {r.status_code} {r.text}")
    kb_id = r.json()['id']
    # wait for chunks
    for _ in range(20):
        time.sleep(0.5)
        rr=requests.get(f"{BASE}/api/knowledge-bases/{kb_id}")
        if rr.ok and rr.json().get('chunk_count',0)>0: break
    return kb_id

def run():
    texts=[
        "Machine learning enables models to learn patterns from data. Neural networks and gradient descent...",
        "Natural language processing models analyze text sequences and attention mechanisms...",
        "Quantum computing uses superposition and entanglement to solve certain problems faster..."
    ]
    kb_id=create_kb(f'validate_{int(time.time())}', texts)
    print('KB:', kb_id)

    def s(body):
        r=requests.post(f"{BASE}/api/knowledge-bases/{kb_id}/search", json=body)
        return r.status_code, r.json()

    # 1 Semantic
    st,js = s({'query':'neural networks','search_type':'semantic','top_k':3})
    print('\n[Semantic] status',st,'count',len(js.get('results',[])))

    # 2 Keyword
    st,js2 = s({'query':'superposition entanglement','search_type':'keyword','top_k':3})
    print('[Keyword] status',st,'count',len(js2.get('results',[])))

    # 3 Hybrid
    st,js3 = s({'query':'quantum computing','search_type':'hybrid','top_k':3})
    sources={r['chunk']['metadata'].get('source') for r in js3.get('results',[])}
    print('[Hybrid] status',st,'count',len(js3.get('results',[])),'sources',sources)

    # 4 Alpha
    st,js4 = s({'query':'quantum computing','search_type':'hybrid','top_k':3,'alpha':0.8})
    print('[Alpha=0.8] count',len(js4.get('results',[])))

    # 5 RRF_K
    st,js5 = s({'query':'quantum computing','search_type':'hybrid','top_k':3,'rrf_k':30})
    print('[RRF_K=30] count',len(js5.get('results',[])))

    # 6 TopK
    st,js6 = s({'query':'quantum computing','search_type':'hybrid','top_k':2})
    print('[TopK=2] count',len(js6.get('results',[])))

    # 7 Threshold
    st,js7 = s({'query':'quantum computing','search_type':'semantic','top_k':5,'similarity_threshold':0.1})
    st2,js8 = s({'query':'quantum computing','search_type':'semantic','top_k':5,'similarity_threshold':0.7})
    print('[Threshold] 0.1->',len(js7.get('results',[])),' 0.7->',len(js8.get('results',[])))

    # 8 Context window
    st,js9 = s({'query':'quantum computing','search_type':'semantic','top_k':1,'enable_surrounding_chunks':True,'neighboring_chunks_count':2})
    cnt=len(js9.get('results',[]))
    ctx=sum(1 for r in js9.get('results',[]) if r['chunk']['metadata'].get('is_context_chunk'))
    print('[Context window] count',cnt,'context',ctx)

    requests.delete(f"{BASE}/api/knowledge-bases/{kb_id}")

if __name__=='__main__': run()
