const BASE = import.meta.env.VITE_API_BASE as string;

export async function postPreview(form: FormData) {
  form.set('flatten','true');
  const res = await fetch(`${BASE}/api/knowledge-bases/preview`, { method: 'POST', body: form });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

export async function createKb(form: FormData) {
  const res = await fetch(`${BASE}/api/knowledge-bases`, { method: 'POST', body: form });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

export async function getContent(kbId: string, page=1, pageSize=50, sourceFile?: string) {
  const url = new URL(`${BASE}/api/knowledge-bases/${encodeURIComponent(kbId)}/content`);
  url.searchParams.set('flatten','true');
  url.searchParams.set('page', String(page));
  url.searchParams.set('page_size', String(pageSize));
  if (sourceFile) url.searchParams.set('source_file', sourceFile);
  const res = await fetch(url);
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}


export async function getChunkDetails(kbId: string, chunkId: string) {
  const res = await fetch();
}
