<template>
  <div style="display:grid; gap:16px; padding:16px;">
    <Banner v-model="bannerVisible" variant="warning" v-if="!apiBase">
      API base is not configured. Set VITE_API_BASE in .env.
    </Banner>
    <form @submit.prevent="onPreview" style="display:grid; gap:12px;">
      <div>
        <label>Files/Zip</label>
        <input name="files" data-testid="file-input" type="file" multiple @change="onFilesChange" />
      </div>

      <div style="display:flex; gap:12px; flex-wrap:wrap;">
        <input v-model.number="form.chunk_size" type="number" placeholder="chunk_size" />
        <input v-model.number="form.chunk_overlap" type="number" placeholder="chunk_overlap" />
        <input v-model="form.chunking_strategy" placeholder="strategy (recursive|semantic|token...)" />
        <label>
          <input v-model="form.enable_llm_enrichment" type="checkbox" /> Enable LLM enrichment
        </label>
        <input v-model.number="form.max_files" type="number" placeholder="max_files" />
        <input v-model.number="form.max_chunks_per_file" type="number" placeholder="max_chunks_per_file" />
      </div>

      <div style="display:flex; gap:12px;">
        <textarea v-model="form.user_metadata" rows="3" placeholder="user_metadata JSON (optional)" />
        <textarea v-model="form.per_file_metadata" rows="3" placeholder="per_file_metadata JSON (optional)" />
      </div>

      <button :disabled="loading" type="submit">Preview</button>
    </form>

    <div v-if="columns.length" style="overflow:auto; border:1px solid #ddd;">
      <table style="width:100%; border-collapse:collapse;">
        <thead>
          <tr>
            <th v-for="c in columns" :key="c" style="text-align:left; border-bottom:1px solid #eee; padding:8px;">
              {{ c.replaceAll('_',' ') }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(r, idx) in rows" :key="idx">
            <td v-for="c in columns" :key="c" style="padding:8px; border-bottom:1px solid #f5f5f5;">
              {{ renderCell(r[c]) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="suggestions" style="display:grid; gap:8px;">
      <strong>Suggestions</strong>
      <div>Recommended metadata keys: {{ (suggestions.user_metadata_keys || []).join(', ') }}</div>
      <div>Multi-vector fields: {{ (suggestions.multi_vector_fields || []).join(', ') }}</div>
      <div>LLM enrichment recommended: {{ String(suggestions.llm_enrichment_recommended) }}</div>
    </div>

    <form @submit.prevent="onSaveKb" style="display:grid; gap:12px;">
      <strong>Save Knowledge Base</strong>
      <input v-model="save.name" placeholder="KB name" required />
      <input v-model="save.description" placeholder="KB description" />
      <input v-model="save.tags" placeholder="tags (comma-separated)" />
      <input v-model="save.group" placeholder="group" />
      <input v-model="save.search_type" placeholder="search_type" />
      <input v-model.number="save.top_k" type="number" placeholder="top_k" />
      <input v-model.number="save.similarity_threshold" type="number" step="0.01" placeholder="similarity_threshold" />
      <input v-model="save.vector_db_type" placeholder="vector_db_type" />
      <label>
        <input v-model="save.enable_multi_vector" type="checkbox" /> Enable Multi-Vector
      </label>
      <input v-model="save.multi_vector_fields" placeholder='override ["title","summary"] JSON (optional)' />
      <input v-model.number="save.default_title_alpha" type="number" step="0.01" placeholder="default_title_alpha (optional)" />
      <input v-model="save.default_field_alphas" placeholder='{"summary":0.2} (optional JSON)' />
      <input v-model="save.user_metadata" placeholder="copy from preview if desired" />
      <input v-model="save.per_file_metadata" placeholder="copy from preview if desired" />
      <button type="submit">Save KB</button>
    </form>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue';
import Banner from '@/components/Banner.vue';
import { postPreview, createKb } from '@/services/api';

const loading = ref(false);
const files = ref<File[]>([]);

const form = ref({
  chunk_size: 500,
  chunk_overlap: 50,
  chunking_strategy: '',
  enable_llm_enrichment: false,
  max_files: 3,
  max_chunks_per_file: 5,
  user_metadata: '',
  per_file_metadata: ''
});

const apiBase = import.meta.env.VITE_API_BASE as string | undefined;
const bannerVisible = ref<boolean>(!apiBase);

const rows = ref<any[]>([]);
const columns = ref<string[]>([]);
const suggestions = ref<any | null>(null);

const save = ref({
  name: '',
  description: '',
  tags: '',
  group: 'Knowledge Bases',
  search_type: 'semantic',
  top_k: 5,
  similarity_threshold: 0.7,
  vector_db_type: 'faiss',
  enable_multi_vector: false,
  multi_vector_fields: '',
  default_title_alpha: undefined as number | undefined,
  default_field_alphas: '',
  user_metadata: '',
  per_file_metadata: '',
});

function onFilesChange(e: Event) {
  const target = e.target as HTMLInputElement;
  files.value = Array.from(target.files || []);
}

function renderCell(val: any) {
  if (Array.isArray(val)) return val.join(', ');
  if (typeof val === 'object' && val !== null) return JSON.stringify(val);
  return val ?? '';
}

async function onPreview() {
  const fd = new FormData();
// include files and chunking in save as well so backend has context if desired
files.value.forEach(f => fd.append('files', f));
fd.set('chunk_size', String(form.value.chunk_size));
fd.set('chunk_overlap', String(form.value.chunk_overlap));
if (form.value.chunking_strategy) fd.set('chunking_strategy', form.value.chunking_strategy);
if (form.value.enable_llm_enrichment) fd.set('enable_llm_enrichment', 'true');
fd.set('max_files', String(form.value.max_files));
fd.set('max_chunks_per_file', String(form.value.max_chunks_per_file));
if (form.value.user_metadata) fd.set('user_metadata', form.value.user_metadata);
if (form.value.per_file_metadata) fd.set('per_file_metadata', form.value.per_file_metadata);

loading.value = true;
  try {
    const { preview, suggestions: sugg } = await postPreview(fd);
    columns.value = preview.columns || [];
    rows.value = preview.rows || [];
    suggestions.value = sugg || null;
  } finally {
    loading.value = false;
  }
}

async function onSaveKb() {
  const fd = new FormData();
  // include files for create
  files.value.forEach(f => fd.append('files', f));
  fd.set('name', save.value.name);
  fd.set('description', save.value.description);
  fd.set('tags', save.value.tags);
  fd.set('group', save.value.group);
  fd.set('search_type', save.value.search_type);
  fd.set('top_k', String(save.value.top_k));
  fd.set('similarity_threshold', String(save.value.similarity_threshold));
  fd.set('vector_db_type', save.value.vector_db_type);
  if (save.value.enable_multi_vector) fd.set('enable_multi_vector', 'true');

  if (!save.value.multi_vector_fields && suggestions.value?.multi_vector_fields) {
    fd.set('multi_vector_fields', JSON.stringify(suggestions.value.multi_vector_fields));
  } else if (save.value.multi_vector_fields) {
    fd.set('multi_vector_fields', save.value.multi_vector_fields);
  }

  if (save.value.default_title_alpha !== undefined) {
    fd.set('default_title_alpha', String(save.value.default_title_alpha));
  }
  if (save.value.default_field_alphas) {
    try { JSON.parse(save.value.default_field_alphas) } catch { alert('Invalid JSON for default_field_alphas'); return }
    fd.set('default_field_alphas', save.value.default_field_alphas);
  }
  if (save.value.user_metadata) fd.set('user_metadata', save.value.user_metadata);
  if (save.value.per_file_metadata) fd.set('per_file_metadata', save.value.per_file_metadata);

  try {
    const res = await createKb(fd);
    alert(`KB created: ${res.name}`);
  } catch (e: any) {
    alert(e?.message || 'Failed to create KB');
  }
}
</script>
